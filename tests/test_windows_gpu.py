import json
from pathlib import Path
import sys
import tempfile
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from desktop_gpu import summarize
from gpu_preferences import Preferences,power_saving,candidates,eligible
from windows_work import WorkSampler,app_path
from data_paths import migrate_legacy


class Registry:
    HKEY_CURRENT_USER=1;KEY_READ=1;KEY_WRITE=2;REG_SZ=1
    def __init__(self):self.values={};self.writes=[]
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def CreateKeyEx(self,*args):return self
    def OpenKey(self,*args):return self
    def QueryValueEx(self,key,name):
        if name not in self.values:raise FileNotFoundError(name)
        return self.values[name],1
    def SetValueEx(self,key,name,unused,kind,value):self.values[name]=value;self.writes.append((name,value))
    def DeleteValue(self,key,name):del self.values[name]
    def FlushKey(self,key):pass


class DesktopTests(unittest.TestCase):
    def test_legacy_wal_data_migrates_once_without_overwriting_existing_history(self):
        with tempfile.TemporaryDirectory() as folder:
            source=Path(folder)/'legacy';source.mkdir();target=Path(folder)/'canonical'
            db=sqlite3.connect(source/'monitor.sqlite3');db.execute('pragma journal_mode=WAL');db.execute('create table test(id integer)');db.execute('insert into test values(1)');db.commit()
            (source/'settings.json').write_text('{}')
            self.assertTrue(migrate_legacy(source,target));copy=sqlite3.connect(target/'monitor.sqlite3')
            self.assertEqual(copy.execute('pragma quick_check').fetchone()[0],'ok');self.assertEqual(copy.execute('select id from test').fetchone()[0],1);copy.close()
            db.execute('insert into test values(2)');db.commit();db.close()
            self.assertFalse(migrate_legacy(source,target));copy=sqlite3.connect(target/'monitor.sqlite3');self.assertEqual(copy.execute('select count(*) from test').fetchone()[0],1);copy.close()
    def test_integrated_type_and_physical_routing_are_separate(self):
        adapters=[dict(name='Intel Arc',vendor=1,device=1,integrated=False),dict(name='AMD iGPU',vendor=2,device=2,integrated=True)]
        outputs=[dict(id='n',vendor=1,device=1,attached=True,primary=True),dict(id='i',vendor=2,device=2,attached=False,primary=False)]
        data=summarize(adapters,outputs)
        self.assertTrue(data['has_igpu']);self.assertEqual(data['state'],'cable_required');self.assertFalse(data['all_desktop_on_igpu'])
        outputs[0]['attached']=False;outputs[0]['primary']=False;outputs[1].update(attached=True,primary=True)
        data=summarize(adapters,outputs);self.assertEqual(data['state'],'igpu_primary');self.assertTrue(data['all_desktop_on_igpu'])
    def test_unknown_is_not_reported_as_absent_or_ready(self):
        data=summarize([],[],'DXCore unavailable');self.assertEqual(data['state'],'unknown');self.assertFalse(data['has_igpu'])


class PreferenceTests(unittest.TestCase):
    def test_batch_mixed_preferences_is_deferred_until_commit_and_validates_all(self):
        registry=Registry();topology=dict(has_igpu=True,adapters=[dict(integrated=False)])
        with tempfile.TemporaryDirectory() as folder,patch.dict(sys.modules,winreg=registry),patch('gpu_preferences.app_path',side_effect=lambda pid,created:'C:/Apps/'+('chrome.exe' if pid==1 else 'msedge.exe')):
            preferences=Preferences(folder)
            preferences.batch([dict(pid=1,created=1,mode='power_saving'),dict(pid=2,created=2,mode='high_performance')],topology)
            self.assertEqual(registry.values['C:/Apps/chrome.exe'],'GpuPreference=1;');self.assertEqual(registry.values['C:/Apps/msedge.exe'],'GpuPreference=2;')
            count=len(registry.writes)
            with self.assertRaises(ValueError):preferences.batch([dict(pid=1,created=1,mode='system'),dict(pid=2,created=2,mode='invalid')],topology)
            self.assertEqual(len(registry.writes),count)
            rows=preferences.describe([]);self.assertEqual({r['preference'] for r in rows},{'power_saving','high_performance'})
            preferences.batch([dict(pid=None,path='C:/Apps/chrome.exe',mode='high_performance')],topology)
            self.assertEqual(registry.values['C:/Apps/chrome.exe'],'GpuPreference=2;')
    def test_unrecorded_closed_path_cannot_be_modified(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):Preferences(folder).batch([dict(pid=None,path='C:/Apps/chrome.exe',mode='system')],{})
    def test_return_to_discrete_includes_closed_apps_and_preserves_original_undo(self):
        registry=Registry();path='C:/Apps/chrome.exe';registry.values[path]='AutoHDREnable=1;GpuPreference=2;'
        with tempfile.TemporaryDirectory() as folder,patch.dict(sys.modules,winreg=registry),patch('gpu_preferences.app_path',return_value=path):
            preferences=Preferences(folder)
            preferences.apply([dict(pid=1,created=1)],dict(has_igpu=True))
            self.assertIn('GpuPreference=1;',registry.values[path])
            result=preferences.apply([],dict(adapters=[dict(integrated=False)]),True)
            self.assertEqual(len(result['applied']),1);self.assertEqual(registry.values[path],'AutoHDREnable=1;GpuPreference=2;')
            preferences.restore();self.assertEqual(registry.values[path],'AutoHDREnable=1;GpuPreference=2;')
    def test_return_to_discrete_requires_confirmed_discrete_gpu(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):Preferences(folder).apply([],dict(adapters=[dict(integrated=True)]),True)
    def test_candidate_groups_child_process_memory_and_sorts_discrete_gpu(self):
        def process(pid,name,path):
            info=dict(pid=pid,name=name,create_time=pid)
            return SimpleNamespace(info=dict(pid=pid),as_dict=lambda *a,**k:info,exe=lambda:path)
        processes=[process(1,'chrome.exe','C:/Apps/chrome.exe'),process(2,'chrome.exe','C:/Apps/chrome.exe'),process(3,'editor.exe','C:/Apps/editor.exe'),process(4,'editor.exe','C:/Apps/editor.exe'),process(5,'python.exe','C:/AI/python.exe')]
        memory=dict(items=[dict(pid=pid,created=pid,ram_bytes=ram,gpu_dedicated_bytes=gpu,gpu_by_adapter={'10':dict(gpu_dedicated_bytes=dgpu),'20':dict(gpu_dedicated_bytes=gpu-dgpu)}) for pid,ram,gpu,dgpu in [(1,100,0,0),(2,200,80,20),(3,300,0,0),(4,400,70,70),(5,1000,1000,1000)]])
        with patch('gpu_preferences.visible_pids',return_value={1,3,5}),patch('gpu_preferences.can_query_memory',return_value=True),patch('gpu_preferences.psutil.process_iter',return_value=processes):
            rows=candidates(memory,[dict(luid=10,integrated=False),dict(luid=20,integrated=True)])
        self.assertEqual([r['name'] for r in rows],['editor.exe','chrome.exe'])
        self.assertEqual(rows[0]['dgpu_bytes'],70);self.assertEqual(rows[0]['ram_bytes'],700);self.assertEqual(rows[0]['process_count'],2)
        self.assertEqual(rows[1]['dgpu_bytes'],20);self.assertEqual(rows[1]['gpu_bytes'],80)
    def test_visible_system_and_compute_windows_are_not_candidates(self):
        self.assertFalse(eligible('C:/Windows/System32/dwm.exe',1,{1}))
        self.assertFalse(eligible('C:/AI/python.exe',2,{2}))
        self.assertFalse(eligible('C:/Apps/service.exe',3,set()))
    def test_corrupt_backup_is_not_overwritten(self):
        registry=Registry()
        with tempfile.TemporaryDirectory() as folder,patch.dict(sys.modules,winreg=registry):
            preferences=Preferences(folder);preferences.path.write_text('{broken')
            with self.assertRaises(ValueError):preferences.apply([],dict(has_igpu=True))
            self.assertEqual(preferences.path.read_text(),'{broken');self.assertEqual(registry.writes,[])
    def test_preserve_unrelated_preferences(self):
        self.assertEqual(power_saving('AutoHDREnable=1;GpuPreference=2;Other=abc;'),'AutoHDREnable=1;Other=abc;GpuPreference=1;')
    def test_backup_before_write_exact_undo_and_external_conflict(self):
        registry=Registry();path='C:/Apps/chrome.exe';registry.values[path]='GpuPreference=2;AutoHDREnable=1;'
        with tempfile.TemporaryDirectory() as folder,patch.dict(sys.modules,winreg=registry),patch('gpu_preferences.app_path',return_value=path):
            preferences=Preferences(folder)
            result=preferences.apply([dict(pid=1,created=1)],dict(has_igpu=True,error=None))
            self.assertTrue(result['requires_app_restart'])
            backup=json.loads(preferences.path.read_text());self.assertEqual(backup['values'][path]['before'],'GpuPreference=2;AutoHDREnable=1;')
            registry.values[path]='GpuPreference=2;Different=1;'
            self.assertEqual(preferences.restore()['conflicts'],[path]);self.assertEqual(registry.values[path],'GpuPreference=2;Different=1;')
            registry.values[path]=backup['values'][path]['applied']
            self.assertEqual(preferences.restore()['restored'],[path]);self.assertEqual(registry.values[path],'GpuPreference=2;AutoHDREnable=1;')
    def test_compute_processes_and_absent_igpu_are_not_changed(self):
        registry=Registry()
        with tempfile.TemporaryDirectory() as folder,patch.dict(sys.modules,winreg=registry),patch('gpu_preferences.app_path',return_value='C:/AI/python.exe'):
            preferences=Preferences(folder)
            with self.assertRaises(ValueError):preferences.apply([dict(pid=1,created=1)],dict(has_igpu=True))
            with self.assertRaises(ValueError):preferences.apply([],dict(has_igpu=False))
            self.assertEqual(registry.writes,[])
    def test_durable_backup_failure_prevents_registry_write(self):
        registry=Registry()
        with tempfile.TemporaryDirectory() as folder,patch.dict(sys.modules,winreg=registry),patch('gpu_preferences.app_path',return_value='C:/Apps/chrome.exe'),patch('gpu_preferences.write_json',side_effect=OSError('disk full')):
            with self.assertRaises(OSError):Preferences(folder).apply([dict(pid=1,created=1)],dict(has_igpu=True))
            self.assertEqual(registry.writes,[])


class WorkTests(unittest.TestCase):
    def test_cpu_normalized_to_machine_pid_reuse_and_io_rates(self):
        info=dict(pid=10,name='app',create_time=1,cpu_times=SimpleNamespace(user=1,system=0),memory_info=SimpleNamespace(rss=500,private=600))
        process=SimpleNamespace(info=dict(pid=10),as_dict=lambda *a,**kw:dict(info))
        sampler=WorkSampler()
        with patch('windows_work.psutil.process_iter',return_value=[process]),patch('windows_work.can_query_memory',return_value=True),patch('windows_work.psutil.cpu_count',return_value=4),patch('windows_work.psutil.disk_partitions',return_value=[]),patch('windows_work.psutil.net_io_counters',side_effect=[SimpleNamespace(bytes_sent=10,bytes_recv=20),SimpleNamespace(bytes_sent=30,bytes_recv=60),SimpleNamespace(bytes_sent=40,bytes_recv=70)]),patch('windows_work.psutil.disk_io_counters',return_value=SimpleNamespace(read_bytes=10,write_bytes=20)),patch('windows_work.time.monotonic',side_effect=[0,2,4]):
            first=sampler.sample();self.assertIsNone(first['processes'][0]['cpu_percent'])
            info['cpu_times']=SimpleNamespace(user=3,system=0)
            second=sampler.sample();self.assertEqual(second['processes'][0]['cpu_percent'],25);self.assertEqual(second['rates']['net_recv'],20)
            info['create_time']=2
            third=sampler.sample();self.assertIsNone(third['processes'][0]['cpu_percent'])
    def test_changed_pid_cannot_select_another_application(self):
        with patch('windows_work.psutil.Process',return_value=SimpleNamespace(create_time=lambda:2,exe=lambda:'other.exe')):
            with self.assertRaises(ValueError):app_path(10,1)
