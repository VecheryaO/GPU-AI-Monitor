import asyncio
import copy
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import subprocess
import time
import psutil
from types import SimpleNamespace
import unittest
from unittest.mock import patch,AsyncMock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import queue_jobs
from job_control import JobControls
from ai_processes import classify
from storage import Store
from service import Monitor
from bionic_control import job_lock,write_json


class QueueTests(unittest.TestCase):
    def test_preview_reads_atomic_snapshot_while_dispatcher_holds_submission_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'jobs').mkdir();path=root/'jobs/one.json';write_json(path,dict(job_id='one',dispatch_status='starting'))
            with job_lock(path):
                self.assertEqual(queue_jobs.read_record(root,'one',lock=False)['dispatch_status'],'starting')
    def test_comfy_repeat_is_new_fifo_job_and_keeps_original(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'jobs').mkdir()
            original=dict(job_id='old',created_at=1,model_key='flux',dispatch_status='completed',upstream_id='prompt',started_at=2,finished_at=3,cancel_requested_at=2,workflow={'1':{'class_type':'Test'}},comfyui='http://127.0.0.1:8188')
            before=copy.deepcopy(original);new=queue_jobs.clone(root,original,'new')
            self.assertEqual(original,before);self.assertEqual(new['dispatch_status'],'waiting');self.assertNotIn('upstream_id',new);self.assertNotIn('started_at',new);self.assertEqual(new['restarted_from'],'old');self.assertGreater(new['created_at'],1)
            with self.assertRaises(ValueError):queue_jobs.clone(root,original,'new')
            self.assertEqual(len(list((root/'jobs').glob('*.json'))),1)
    def test_3d_repeat_copies_input_and_never_overwrites_previous_mesh(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'jobs').mkdir();image=root/'image.png';image.write_bytes(b'original');mesh=root/'mesh-old.glb';mesh.write_bytes(b'mesh')
            record=dict(job_id='old',executor='local_3d',model_key='triposr',image_path=str(image),output_dir=str(root/'work'/'old'),result_path=str(mesh),process_pid=123,process_created=1,dispatch_status='completed')
            new=queue_jobs.clone(root,record,'new')
            self.assertNotIn('process_pid',new);self.assertEqual(Path(new['image_path']).read_bytes(),b'original');self.assertNotEqual(new['result_path'],str(mesh));self.assertEqual(mesh.read_bytes(),b'mesh')
    def test_identity_reuse_blocks_kill(self):
        process=SimpleNamespace(create_time=lambda:2,exe=lambda:'python.exe',cmdline=lambda:['python.exe'])
        with patch('queue_jobs.psutil.Process',return_value=process):
            with self.assertRaises(ValueError):queue_jobs.recheck(dict(pid=1,created=1,exe='python.exe',args=['python.exe']))
    def test_windows_apps_and_ai_frontend_renderers_are_excluded(self):
        self.assertIsNone(classify('C:/Windows/explorer.exe',['explorer.exe']))
        self.assertIsNone(classify('C:/Apps/chrome.exe',['chrome.exe','--type=gpu-process']))
        self.assertIsNone(classify('C:/Apps/LM Studio.exe',['LM Studio.exe','--type=gpu-process']))
        self.assertEqual(classify('C:/AI/python.exe',['python.exe','C:/AI/ComfyUI/main.py']),'ComfyUI')
        self.assertEqual(classify('C:/AI/llama-server.exe',['llama-server.exe']),'LLM')
    def test_changed_record_cannot_be_cancelled(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'jobs').mkdir();record=dict(job_id='one',dispatch_status='waiting');path=root/'jobs/one.json';path.write_text(json.dumps(record));stamp=queue_jobs.record_stamp(record)
            record.update(dispatch_status='running',upstream_id='new');path.write_text(json.dumps(record))
            with self.assertRaises(ValueError):queue_jobs.cancel_record(root,'one',stamp)
            self.assertEqual(json.loads(path.read_text())['dispatch_status'],'running')


class JobPlanTests(unittest.IsolatedAsyncioTestCase):
    async def test_collector_exposes_running_local_ai_job_with_force_control(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'monitor-control.json').write_text('{"revision":2}')
            monitor=Monitor(root);monitor.settings.update(bionic_path=str(root),ports=[8188]);monitor.last_processes=time.time();monitor.last_history=time.time();monitor.last_executor_scan=time.time()
            record=dict(job_id='fixture',dispatch_status='running',executor='local_3d',model_key='triposr',created_at=time.time()-2,started_at=time.time()-1,output_dir=str(root/'work'/'fixture'))
            monitor.index=SimpleNamespace(read=lambda directory:[record]);monitor.fetch=AsyncMock(return_value=None)
            with patch('service.bionic_available',return_value=True),patch('queue_jobs.local_process',return_value=dict(pid=123,created=1)),patch('service.gpu_stats',return_value=([],None)),patch('service.host_stats',return_value=dict(cpu=0,ram_percent=0,ram_total=1,ram_used=0,disk_free=1)):
                await monitor.snapshot(None)
            row=monitor.cache['jobs'][0];self.assertEqual(row['executor'],'local_3d');self.assertTrue(row['live_confirmed']);self.assertTrue(row['can_force']);self.assertEqual(row['process_pid'],123);self.assertTrue(row['can_restart_job']);monitor.close()
    async def test_fresh_fifo_upstream_id_overrides_stale_cached_waiting_state(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'jobs').mkdir();(root/'monitor-control.json').write_text('{"revision":2}')
            record=dict(job_id='old',dispatch_status='running',upstream_id='actual-prompt',workflow={'1':{}},comfyui='http://127.0.0.1:8188');(root/'jobs/old.json').write_text(json.dumps(record))
            store=Store(root/'monitor.sqlite3');row=dict(key='bionic:old',id='old',job_id='old',model='Test',status='waiting',port='8188',signature='x',prompt_id=None);store.job(row)
            monitor=SimpleNamespace(settings=dict(bionic_path=str(root),ports=[8188]),cache=dict(jobs=[row]),executor_busy=set(),store=store,force_tokens={'comfy-token':{}},executor_preview=AsyncMock(return_value=dict(token='comfy-token',warning='Service scope')))
            plan=await JobControls(monitor).preview('restart_job','bionic:old')
            self.assertEqual(row['prompt_id'],'actual-prompt');self.assertEqual(plan['job_route'],'executor');monitor.executor_preview.assert_awaited_once_with('restart',key='bionic:old',port=None);store.close()
    async def test_running_3d_fixture_and_child_are_stopped_before_new_fifo_record(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'jobs').mkdir();(root/'monitor-control.json').write_text('{"revision":2}')
            job_id='fixture-job';image=root/(job_id+'.png');image.write_bytes(b'input');work=root/'work'/job_id;work.mkdir(parents=True)
            script=root/'run.py';script.write_text("import subprocess,sys,time;from pathlib import Path;p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);Path(sys.argv[1]+'.pid').write_text(str(p.pid));time.sleep(60)")
            command=[sys.executable,str(script),str(image),'--output-dir',str(work)];parent=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0));child_pid=None
            try:
                for _ in range(100):
                    if Path(str(image)+'.pid').exists():break
                    await asyncio.sleep(.05)
                child_pid=int(Path(str(image)+'.pid').read_text());created=psutil.Process(parent.pid).create_time()
                record=dict(job_id=job_id,dispatch_status='running',executor='local_3d',model_key='triposr',created_at=time.time()-2,started_at=time.time()-1,process_pid=parent.pid,process_created=created,image_path=str(image),output_dir=str(work),result_path=str(root/('mesh-'+job_id+'.glb')))
                (root/'jobs'/ (job_id+'.json')).write_text(json.dumps(record))
                store=Store(root/'monitor.sqlite3');row=dict(key='bionic:'+job_id,id=job_id,job_id=job_id,model='TripoSR',status='running',port='',signature='x');store.job(row)
                monitor=SimpleNamespace(settings=dict(bionic_path=str(root),ports=[8188]),cache=dict(jobs=[row]),executor_busy=set(),store=store)
                controls=JobControls(monitor);plan=await controls.preview('restart_job',row['key']);self.assertEqual(plan['pid'],parent.pid)
                with patch('job_control.DispatcherPause',return_value=SimpleNamespace(pause=lambda:None,resume=lambda:None)),patch('queue_jobs.ensure_worker'):
                    result=await controls.execute(plan['token'],'job')
                parent.wait(timeout=5);self.assertFalse(psutil.pid_exists(child_pid));self.assertEqual(json.loads((root/'jobs'/(job_id+'.json')).read_text())['dispatch_status'],'cancelled')
                new=json.loads((root/'jobs'/(result['new_job_id']+'.json')).read_text());self.assertEqual(new['dispatch_status'],'waiting');self.assertNotIn('process_pid',new);store.close()
            finally:
                if parent.poll() is None:parent.terminate()
                parent.wait(timeout=5)
                if child_pid and psutil.pid_exists(child_pid):psutil.Process(child_pid).kill()
    async def test_restart_plan_is_one_use_and_keeps_original_result(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'jobs').mkdir();(root/'monitor-control.json').write_text('{"revision":2}')
            record=dict(job_id='old',dispatch_status='completed',workflow={'1':{'class_type':'Test'}},comfyui='http://127.0.0.1:8188',created_at=1)
            (root/'jobs/old.json').write_text(json.dumps(record))
            store=Store(root/'monitor.sqlite3');row=dict(key='bionic:old',id='old',job_id='old',model='Test',status='completed',port='8188',created=1,started=2,finished=3,signature='x');store.job(row)
            monitor=SimpleNamespace(settings=dict(bionic_path=str(root),ports=[8188]),cache=dict(jobs=[]),executor_busy=set(),store=store)
            controls=JobControls(monitor);plan=await controls.preview('restart_job','bionic:old')
            with patch('job_control.DispatcherPause',return_value=SimpleNamespace(pause=lambda:None,resume=lambda:None)),patch('queue_jobs.ensure_worker'):
                result=await controls.execute(plan['token'],'job')
                with self.assertRaises(ValueError):await controls.execute(plan['token'],'job')
            self.assertTrue(result['new_job_id']);self.assertEqual(json.loads((root/'jobs/old.json').read_text()),record);self.assertEqual(len(list((root/'jobs').glob('*.json'))),2);store.close()
    async def test_record_change_after_preview_does_not_repeat(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'jobs').mkdir();(root/'monitor-control.json').write_text('{"revision":2}')
            record=dict(job_id='old',dispatch_status='waiting',workflow={'1':{}},comfyui='http://127.0.0.1:8188');path=root/'jobs/old.json';path.write_text(json.dumps(record))
            store=Store(root/'monitor.sqlite3');row=dict(key='bionic:old',id='old',job_id='old',model='Test',status='waiting',port='8188',signature='x');store.job(row)
            monitor=SimpleNamespace(settings=dict(bionic_path=str(root),ports=[8188]),cache=dict(jobs=[row]),executor_busy=set(),store=store)
            controls=JobControls(monitor);plan=await controls.preview('restart_job','bionic:old');record['dispatch_status']='completed';path.write_text(json.dumps(record))
            with patch('job_control.DispatcherPause',return_value=SimpleNamespace(pause=lambda:None,resume=lambda:None)),patch('queue_jobs.ensure_worker'):
                with self.assertRaises(Exception):await controls.execute(plan['token'],'job')
            self.assertEqual(len(list((root/'jobs').glob('*.json'))),1);store.close()


class InstallerTests(unittest.TestCase):
    def test_patch_preserves_custom_3d_logic_and_is_idempotent(self):
        file=Path(__file__).resolve().parents[1]/'integrations/bionic/install.py'
        spec=importlib.util.spec_from_file_location('installer',file);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        original=(file.parent/'queue_worker.py').read_text(encoding='utf-8')
        patched=module.patch_worker(original)
        self.assertEqual(patched,original);self.assertIn('generation_options',patched);self.assertIn('run_or_resume',patched)


class ResumeTests(unittest.TestCase):
    def module(self):
        path=Path(__file__).resolve().parents[1]/'integrations/bionic/fifo_process.py'
        spec=importlib.util.spec_from_file_location('fifo_child',path);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module
    def test_existing_non_gpu_child_is_adopted_without_relaunch(self):
        module=self.module()
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);script=root/'fixture.py';script.write_text('import time;time.sleep(2)')
            command=[sys.executable,str(script)];child=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                process=psutil.Process(child.pid);record=dict(job_id='fixture',dispatch_status='running',process_pid=child.pid,process_created=process.create_time(),resume_existing_only=True)
                path=root/'fixture.json';write_json(path,record)
                def refresh(path,row):row.clear();row.update(json.loads(path.read_text(encoding='utf-8')))
                with patch.object(module.subprocess,'Popen',side_effect=AssertionError('Must not relaunch an existing child')):
                    outcome=module.run_or_resume(path,record,command,root,root/'run.log',lambda:None,refresh,write_json,job_lock)
                self.assertEqual(outcome.returncode,0);self.assertEqual(record['process_pid'],child.pid)
            finally:
                if child.poll() is None:child.terminate()
                child.wait(timeout=5)
    def test_missing_child_with_unknown_outcome_is_never_replayed(self):
        module=self.module()
        record=dict(job_id='fixture',dispatch_status='running',process_launch_attempted=True,resume_existing_only=True)
        with patch.object(module.psutil,'process_iter',return_value=[]),patch.object(module.subprocess,'Popen',side_effect=AssertionError('Must not replay')):
            with self.assertRaises(RuntimeError):module.run_or_resume(Path('missing'),record,['missing-python.exe','missing.py'],Path('.'),Path('run.log'),lambda:None,lambda *a:None,lambda *a:None,job_lock)
