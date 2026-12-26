import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import time
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from bionic_control import available, cancel_waiting, heartbeat, job_lock, write_json
from storage import Store


class BionicTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
        (self.root/'jobs').mkdir(); self.path=self.root/'jobs'/'chosen.json'
        self.record=dict(job_id='chosen',dispatch_status='waiting',comfyui='http://127.0.0.1:8188',workflow={},model_key='test')
        write_json(self.path,self.record); heartbeat(self.root)

    def tearDown(self): self.tmp.cleanup()

    def test_cancel_only_selected_and_require_live_protocol(self):
        other=self.root/'jobs'/'other.json'; write_json(other,dict(self.record,job_id='other'))
        self.assertEqual(cancel_waiting(self.root,'chosen')['dispatch_status'],'cancelled')
        self.assertEqual(json.loads(other.read_text(encoding='utf-8'))['dispatch_status'],'waiting')
        with self.assertRaises(ValueError): cancel_waiting(self.root,'chosen')
        lease=json.loads((self.root/'monitor-control.json').read_text(encoding='utf-8')); lease['updated']-=60
        write_json(self.root/'monitor-control.json',lease)
        self.assertFalse(available(self.root))
        with self.assertRaises(ValueError): cancel_waiting(self.root,'other')

    def test_path_and_job_identity_are_checked(self):
        with self.assertRaises(ValueError): cancel_waiting(self.root,'../chosen')
        write_json(self.path,dict(self.record,job_id='different'))
        with self.assertRaises(ValueError): cancel_waiting(self.root,'chosen')

    def test_submission_wins_lock_follow_upstream_instead_of_overwriting(self):
        entered=threading.Event(); release=threading.Event(); result=[]
        def submit():
            with job_lock(self.path):
                entered.set(); release.wait(2)
                write_json(self.path,dict(self.record,dispatch_status='running',upstream_id='upstream'))
        worker=threading.Thread(target=submit); worker.start(); self.assertTrue(entered.wait(2))
        cancel=threading.Thread(target=lambda:result.append(cancel_waiting(self.root,'chosen'))); cancel.start()
        release.set(); worker.join(3); cancel.join(3)
        self.assertEqual(result[0]['upstream_id'],'upstream')
        self.assertEqual(json.loads(self.path.read_text(encoding='utf-8'))['dispatch_status'],'running')

    def test_os_lock_serializes_another_dispatcher_process(self):
        code="""import sys,time,json
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from bionic_control import job_lock,write_json
p=Path(sys.argv[2])
with job_lock(p):
 p.with_suffix('.ready').write_text('ready')
 time.sleep(.6)
 row=json.loads(p.read_text(encoding='utf-8'));row.update(dispatch_status='running',upstream_id='child-upstream');write_json(p,row)
"""
        process=subprocess.Popen([sys.executable,'-c',code,str(Path(__file__).resolve().parents[1]),str(self.path)],
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        try:
            deadline=time.monotonic()+5
            while not self.path.with_suffix('.ready').exists() and time.monotonic()<deadline:time.sleep(.02)
            self.assertTrue(self.path.with_suffix('.ready').exists())
            result=cancel_waiting(self.root,'chosen')
            self.assertEqual(result['upstream_id'],'child-upstream')
            self.assertEqual(process.wait(5),0)
        finally:
            if process.poll() is None:process.kill();process.wait()

    def worker(self,ensure):
        bridge=types.ModuleType('server'); bridge.HOME=self.root; bridge.BASE='test'; bridge.JOBS=self.root/'jobs'
        bridge.ensure_comfy=ensure
        bridge.api=lambda path,*a,**kw: {'queue_running':[],'queue_pending':[]} if path=='/queue' else self.fail('Unexpected upstream submission: '+path)
        spec=importlib.util.spec_from_file_location('worker_under_test',Path(__file__).resolve().parents[1]/'integrations'/'bionic'/'queue_worker.py')
        module=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,server=bridge):spec.loader.exec_module(module)
        return module

    def test_cancel_during_service_preparation_prevents_submission_of_stale_record(self):
        module=self.worker(lambda base:cancel_waiting(self.root,'chosen'))
        module.run_job(self.path,dict(self.record))
        self.assertEqual(json.loads(self.path.read_text(encoding='utf-8'))['dispatch_status'],'cancelled')

    def test_uncertain_submission_is_never_automatically_resubmitted(self):
        write_json(self.path,dict(self.record,dispatch_status='starting'))
        module=self.worker(lambda base:None)
        with self.assertRaisesRegex(RuntimeError,'unknown'):module.run_job(self.path,dict(self.record))

    def test_upgrade_creates_readable_backup_and_journal_survives_restart(self):
        db=self.root/'monitor.sqlite3'; old=sqlite3.connect(db)
        old.execute('CREATE TABLE legacy(value TEXT)');old.execute("INSERT INTO legacy VALUES('retained')");old.commit();old.close()
        store=Store(db); action=store.action(dict(key='chosen',job_id='chosen'),'accepted','accepted');store.close()
        reopened=Store(db)
        try:self.assertEqual(reopened.actions('chosen')[0]['id'],action['id'])
        finally:reopened.close()
        backups=list((self.root/'backups').glob('*.sqlite3'));self.assertEqual(len(backups),1)
        copy=sqlite3.connect(backups[0])
        try:
            self.assertEqual(copy.execute('PRAGMA quick_check').fetchone()[0],'ok')
            self.assertEqual(copy.execute('SELECT value FROM legacy').fetchone()[0],'retained')
        finally:copy.close()

    def test_installer_preserves_source_and_handles_cancelled_result(self):
        worker=Path(__file__).resolve().parents[1]/'integrations'/'bionic'/'queue_worker.py'
        (self.root/'queue_worker.py').write_bytes(worker.read_bytes())
        old="def result():\n        if dispatch == 'error':\n            pass\n"
        (self.root/'server.py').write_text(old,encoding='utf-8')
        spec=importlib.util.spec_from_file_location('installer',worker.with_name('install.py'))
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        result=module.install(self.root)
        self.assertTrue(result['installed']);self.assertFalse(result['activated'])
        self.assertEqual((Path(result['backup'])/'server.py').read_text(encoding='utf-8'),old)
        self.assertIn("if dispatch == 'cancelled':",(self.root/'server.py').read_text(encoding='utf-8'))
        self.assertEqual(json.loads(self.path.read_text(encoding='utf-8'))['dispatch_status'],'waiting')
