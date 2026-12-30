import asyncio
import threading
import json
import io
import sqlite3
import zipfile
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from aiohttp.test_utils import TestClient,TestServer
from service import Monitor,validate_settings,DEFAULTS,make_app,VERSION,APP_ID
from storage import Store,signature,csv_text
from energy import EnergyMeter

class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(Path(self.tmp.name)/'test.db')
    def tearDown(self): self.store.close();self.tmp.cleanup()
    def test_old_session_cannot_replace_running_service_identity(self):
        m=Monitor(self.tmp.name)
        m.cache.update(updated=time.time(),version='1.0.0',app_id='historical-app',gpus=[dict(uuid='saved',load=17)])
        m.close()
        reopened=Monitor(self.tmp.name)
        try:
            self.assertEqual(reopened.cache['version'],VERSION)
            self.assertEqual(reopened.cache['app_id'],APP_ID)
            self.assertEqual(reopened.cache['gpus'][0]['load'],17)
            self.assertIn('restored_session',reopened.cache)
            self.assertEqual(reopened.store.session()['snapshot']['version'],'1.0.0')
        finally:reopened.close()
    def test_session_survives_unclean_exit_and_migrates_existing_database(self):
        self.store.sample(time.time(),[dict(uuid='a',power=100)])
        key=self.store.begin_session()
        snapshot=dict(updated=time.time(),gpus=[dict(uuid='a',load=51)],jobs=[dict(key='p',status='running')])
        self.store.save_session(key,snapshot)
        self.store.db.close()  # Simulate an exit without the session close hook.
        self.store=Store(Path(self.tmp.name)/'test.db')
        saved=self.store.session(key)
        self.assertEqual(saved['snapshot'],snapshot)
        self.assertIsNone(saved['ended'])
        self.assertEqual(len(self.store.points(0,time.time())),1)
        self.store.save_session(key,snapshot,ended=True)
        self.assertIsNotNone(self.store.session(key)['ended'])
    def test_restart_restores_snapshot_and_minute_checkpoint(self):
        m=Monitor(self.tmp.name)
        m.cache.update(updated=time.time(),gpus=[dict(uuid='a',load=30)])
        with patch('service.time.monotonic',return_value=100): m.checkpoint()
        m.cache['gpus'][0]['load']=45
        with patch('service.time.monotonic',return_value=159): m.checkpoint()
        self.assertEqual(m.store.session()['snapshot']['gpus'][0]['load'],30)
        with patch('service.time.monotonic',return_value=160): m.checkpoint()
        self.assertEqual(m.store.session()['snapshot']['gpus'][0]['load'],45)
        m.store.close()  # No graceful checkpoint.
        reopened=Monitor(self.tmp.name)
        self.assertEqual(reopened.cache['gpus'][0]['load'],45)
        self.assertIn('restored_session',reopened.cache)
        self.assertEqual(len(reopened.store.sessions()),1)
        reopened.close()
    def test_prediction_requires_comparable_verified_history(self):
        g={'1':{'class_type':'Sampler','inputs':{'steps':20,'seed':123,'text':'one'}}}
        other={'1':{'class_type':'Sampler','inputs':{'steps':20,'seed':456,'text':'two'}}}
        self.assertEqual(signature(g),signature(other))
        now=time.time(); row=dict(signature=signature(g),started=now-5,port='8188',observed=False)
        for i in range(4):self.store.job(dict(row,key=str(i),status='completed',started=now-100,finished=now-70+i))
        self.assertIsNone(self.store.prediction(row,now))
        self.store.job(dict(row,key='4',status='completed',started=now-100,finished=now-68))
        estimate=self.store.prediction(row,now)
        self.assertEqual(estimate['samples'],5);self.assertGreater(estimate['high_seconds'],0)
        self.assertIsNone(self.store.prediction(dict(row,observed=True),now))
        self.assertIsNone(self.store.prediction(dict(row,port='8195'),now))
    def test_notifications_once_and_restart_idempotent(self):
        row=dict(key='8188:p',id='p',port='8188',status='running',model='Test')
        self.store.job(row,notify=True)
        self.store.job(dict(row,status='completed',finished=time.time()),notify=True)
        self.store.job(dict(row,status='completed',finished=time.time()),notify=True)
        self.assertEqual(len(self.store.events()),1)
        self.assertEqual(self.store.jobs()['total'],1)
    def test_old_progress_is_cleared_on_new_node(self):
        row=dict(key='p',status='running',progress={'percent':80})
        self.store.job(row)
        fresh=self.store.job(dict(row,progress=None,eta=None))
        self.assertIsNone(fresh['progress'])
    def test_energy_does_not_bridge_gaps_or_double_count_cards(self):
        for ts in (100,110,150,160):
            self.store.sample(ts,[dict(uuid='a',power=100),dict(uuid='b',power=200)])
        result=self.store.interval_energy(100,160)
        self.assertAlmostEqual(result['kwh'],300*20/3600000)
        self.assertEqual(result['measured_seconds_by_gpu'],{'a':20,'b':20})
        self.assertFalse(result['exclusive'])
        clipped=self.store.interval_energy(105,108)
        self.assertAlmostEqual(clipped['kwh'],300*3/3600000)
    def test_graph_keeps_both_devices(self):
        for ts in range(100,200): self.store.sample(ts,[dict(uuid='a',power=100),dict(uuid='b',power=200)])
        points=self.store.points(100,200,limit=5)
        self.assertEqual({p['uuid'] for p in points},{'a','b'})
        self.assertLessEqual(len(points),12)
    def test_csv_neutralizes_formulas(self):
        self.assertIn("'=HYPERLINK",csv_text([{'name':'=HYPERLINK("x")'}],['name']))
    def test_parameter_filters_and_pagination(self):
        for i in range(7):self.store.job(dict(key=str(i),status='completed',finished=100+i,model='Flux',port='8188'))
        self.assertEqual(self.store.jobs(search='Flux',port='8188',limit=2,offset=2)['total'],7)
        self.assertEqual(len(self.store.jobs(start=103,end=104)['items']),2)
    def test_settings_validation(self):
        for data in ({'tariff':float('nan')},{'ports':[True]},{'ports':[80]},{'notifications':'yes'},{'unknown':1},{'interval':0}):
            with self.assertRaises(ValueError):validate_settings(data,DEFAULTS)
        self.assertEqual(validate_settings({'tariff':0,'ports':[8188,8188]},DEFAULTS)['ports'],[8188])
    def test_energy_save_reload_and_missing_reading(self):
        p=Path(self.tmp.name)/'energy.json';m=EnergyMeter(p)
        m.sample(100,100);m.sample(110,None);m.sample(120,100);self.assertEqual(m.days,{})
        m.sample(130,100);m.save();r=EnergyMeter(p);self.assertEqual(m.days,r.days)

class APITests(unittest.IsolatedAsyncioTestCase):
    async def test_month_summary_loads_saved_sessions_without_double_count(self):
        from datetime import datetime
        now=time.time();day=datetime.fromtimestamp(now,EnergyMeter.tz).strftime('%Y-%m-%d')
        self.m.store.db.execute('DELETE FROM energy_checkpoints');self.m.store.db.commit()
        self.m.settings["tariff"]=3.5
        first=now-30
        self.m.energy.days={day:dict(wh=1000,seconds=30,first_sample=first,last_sample=now)}
        key=self.m.store.begin_session()
        self.m.store.save_session(key,dict(updated=now,energy=dict(date=day,kwh=1,measured_seconds=30,first_sample=first)))
        self.m.energy_history.restore_sessions()
        for _ in range(2):
            response=await self.client.get('/api/energy');self.assertEqual(response.status,200)
            result=(await response.json())['month']
            self.assertEqual(result['kwh'],1);self.assertAlmostEqual(result['cost'],self.m.settings['tariff'])
            self.assertTrue(result['partial']);self.assertEqual(result['tariff_basis'],'current')
        self.assertEqual((await self.client.get('/api/energy?month=2026-13')).status,400)
    async def test_sessions_api_reopens_saved_snapshot(self):
        self.m.cache.update(updated=time.time(),gpus=[dict(uuid='test',load=27)])
        self.m.checkpoint()
        response=await self.client.get('/api/sessions')
        listing=await response.json()
        self.assertEqual(listing['current'],self.m.session_id)
        response=await self.client.get('/api/sessions/'+listing['items'][0]['id'])
        self.assertEqual((await response.json())['snapshot']['gpus'][0]['load'],27)
        response=await self.client.get('/api/sessions/missing')
        self.assertEqual(response.status,404)
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.m=Monitor(self.tmp.name)
        async def idle(app): await asyncio.Event().wait()
        self.m.loop=idle
        self.client=TestClient(TestServer(make_app(self.m)));await self.client.start_server()
    async def asyncTearDown(self): await self.client.close();self.tmp.cleanup()
    async def test_archive_work_does_not_block_status(self):
        for method,path in [('backup_bytes','/api/backup'),('points','/api/history?start=0&end=100')]:
            entered=threading.Event()
            release=threading.Event()
            original=getattr(Store,method)
            def blocked(store,*args):
                entered.set()
                if not release.wait(5):raise AssertionError('Status blocked by archive')
                return original(store,*args)
            with patch.object(Store,method,blocked):
                request=asyncio.ensure_future(self.client.get(path))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait,3))
                    status=await asyncio.wait_for(self.client.get('/api/status'),2)
                    self.assertEqual((await status.json())['app_id'],APP_ID)
                    self.assertFalse(request.done())
                finally:
                    release.set()
                    result=await request
                    await result.read()
                self.assertEqual(result.status,200)

    async def test_prune_separates_gpus_and_keeps_incomplete_minutes(self):
        db=self.m.store
        for ts in (0,2,1798,1800,1802,1860,1862):
            db.sample(ts,[dict(uuid='a',power=ts),dict(uuid='b',power=100)])
        await db.maintain(7*86400+1875)
        self.assertEqual(db.db.execute('SELECT count(*) FROM samples').fetchone()[0],4)
        self.assertEqual(db.db.execute('SELECT count(*) FROM minutes').fetchone()[0],6)
        self.assertEqual([v['power'] for v in db.points(0,1859,'a',5000)],[1,1798,1801])
        self.assertEqual([v['power'] for v in db.points(0,1859,'b',5000)],[100]*3)

    async def test_reader_sees_one_snapshot_across_compaction(self):
        store=self.m.store
        store.sample(60,[dict(uuid='a',power=100)])
        loop=asyncio.get_running_loop()
        def read(other):
            count=other.db.execute('SELECT count(*) FROM minutes').fetchone()[0]
            asyncio.run_coroutine_threadsafe(store.maintain(8*86400),loop).result(5)
            return count+other.db.execute('SELECT count(*) FROM samples').fetchone()[0]
        self.assertEqual(await store.offload(read),1)
        self.assertEqual(store.db.execute('SELECT count(*) FROM minutes').fetchone()[0],1)

    async def test_status_age_uses_live_monotonic_clock(self):
        self.m.cache['updated']=time.time()+3600
        self.m.live_sample=time.monotonic()-2
        status=await (await self.client.get('/api/status')).json()
        self.assertGreaterEqual(status['sample_age_seconds'],2)
        self.assertLess(status['sample_age_seconds'],10)

    async def test_optional_sources_and_no_invented_cost(self):
        headers={'X-GPU-Monitor':'1'}
        config=await (await self.client.get('/api/settings')).json()
        self.assertEqual(config['ports'],[])
        self.assertIsNone((await (await self.client.get('/api/energy')).json())['month']['cost'])
        for rate in (0, 2.5, None):
            response=await self.client.post('/api/settings',json=dict(ports=[],bionic_path='',output_path='',tariff=rate),headers=headers)
            self.assertEqual(response.status,200)
            month=(await (await self.client.get('/api/energy')).json())['month']
            self.assertEqual(month['cost'],None if rate is None else month['kwh']*rate)
        with patch('service.Path.glob',side_effect=AssertionError('unconfigured directory')):
            self.assertEqual(self.m.index.read(''),[])

    async def test_settings_guard_and_round_trip(self):
        r=await self.client.post('/api/settings',json={'tariff':3});self.assertEqual(r.status,403)
        r=await self.client.post('/api/settings',json={'tariff':3},headers={'X-GPU-Monitor':'1','Origin':'https://evil.invalid'});self.assertEqual(r.status,403)
        r=await self.client.post('/api/settings',json={'tariff':3,'theme':'light'},headers={'X-GPU-Monitor':'1'});self.assertEqual(r.status,200)
        self.assertEqual((await r.json())['tariff'],3)
        self.assertEqual(json.loads((Path(self.tmp.name)/'settings.json').read_text(encoding='utf-8'))['theme'],'light')
    async def test_status_csp_and_bad_ranges(self):
        r=await self.client.get('/api/status');self.assertEqual((await r.json())['version'],VERSION)
        self.assertIn("frame-ancestors 'none'",r.headers['Content-Security-Policy'])
        self.assertEqual((await self.client.get('/api/history?start=nan&end=100')).status,400)
        self.assertEqual((await self.client.get('/api/history?start=200&end=100')).status,400)
        self.assertEqual((await self.client.get('/api/status',headers={'Host':'evil.invalid'})).status,403)
    async def test_assets_reject_unconfigured_ports_and_paths(self):
        self.m.settings["ports"]=[8188]
        self.assertEqual((await self.client.get('/api/asset?port=9999&filename=x&type=output')).status,400)
        self.assertEqual((await self.client.get('/api/asset?port=8188&filename=../x&type=output')).status,400)
    async def test_diagnostic_does_not_contain_prompts(self):
        self.m.cache['services']=[dict(port=8190,online=True,path='SECRET_PROMPT')]
        self.m.cache['gpu_error']='SECRET_PROMPT'
        self.m.cache['jobs']=[{'caption':'SECRET_PROMPT'}]
        text=await (await self.client.get('/api/diagnostic')).text()
        self.assertNotIn('SECRET_PROMPT',text);self.assertNotIn('bionic_path',text)
    async def test_backup_contains_consistent_database_and_settings(self):
        self.m.store.job(dict(key='one',status='completed',model='A',finished=100))
        response=await self.client.get('/api/backup')
        self.assertEqual(response.status,200)
        with zipfile.ZipFile(io.BytesIO(await response.read())) as backup:
            self.assertIn('settings.json',backup.namelist())
            restored=sqlite3.connect(':memory:');restored.deserialize(backup.read('monitor.sqlite3'))
            self.assertEqual(restored.execute('SELECT COUNT(*) FROM jobs').fetchone()[0],1);restored.close()
    async def test_direct_history_maps_errors_times_and_outputs(self):
        row=self.m.history_job(8188,'abc',{'prompt':[0,'abc',{'1':{'class_type':'SaveImage','inputs':{'filename_prefix':'Test'}}},{}],
            'status':{'completed':False,'status_str':'error','messages':[['execution_start',{'timestamp':1000000000000}],['execution_error',{'timestamp':1000000001000,'exception_message':'out of memory'}]]},
            'outputs':{'1':{'images':[{'filename':'a.png','type':'output'}]}}},{})
        self.assertEqual(row['status'],'error');self.assertEqual(row['duration_seconds'],1)
        self.assertEqual(row['outputs'][0]['filename'],'a.png')
    async def test_threshold_duration_and_recovery(self):
        gpu=dict(uuid='gpu',name='Test',temperature=90,memory_used=1,memory_total=10)
        self.m.check_thresholds([gpu],100);self.m.check_thresholds([gpu],110);self.assertEqual(len(self.m.store.events()),0)
        self.m.check_thresholds([gpu],131);self.m.check_thresholds([gpu],140);self.assertEqual(len(self.m.store.events()),1)
        gpu['temperature']=40;self.m.check_thresholds([gpu],150);self.assertEqual(len(self.m.store.events()),2)
    async def test_parallel_ports_never_share_progress(self):
        self.m.settings['ports']=[8188,8195];self.m.settings['bionic_path']=self.tmp.name
        async def source(session,port,path):
            if path=='/queue':return {'queue_running':[[1,'same-id',{},{}]],'queue_pending':[]}
            if path.startswith('/gpu-monitor/events'):
                return {'last':2,'events':[{'seq':1,'type':'execution_start','ts':100,'data':{'prompt_id':'same-id'}},
                       {'seq':2,'type':'progress','data':{'prompt_id':'same-id','value':1 if port==8188 else 9,'max':10}}]}
            return {}
        self.m.fetch=source
        with patch('service.gpu_stats',return_value=([],None)),patch('service.host_stats',return_value={'cpu':1,'ram_percent':1}),patch('service.process_stats',return_value=[]):
            await self.m.snapshot(None)
        rows={j['port']:j for j in self.m.cache['jobs']}
        self.assertEqual(rows['8188']['progress']['percent'],10);self.assertEqual(rows['8195']['progress']['percent'],90)
        self.assertEqual(rows['8188']['started'],100);self.assertFalse(rows['8188']['observed'])

if __name__=='__main__':unittest.main()
