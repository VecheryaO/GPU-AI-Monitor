import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from service import Monitor, make_app
from bionic_control import heartbeat,write_json


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.m=Monitor(self.tmp.name)
        self.row=dict(key='8188:p',prompt_id='p',port='8188',status='running',model='Test')
        self.m.settings['ports']=[8188]
        self.m.settings['stall_seconds']=60
        self.m.bridge_current[(8188,'p')]=dict(type='progress',data=dict(value=1,max=10))
    def tearDown(self):self.m.close();self.tmp.cleanup()
    def tick(self,now,load=0):self.m.assess_activity([self.row],[dict(load=load)],now)
    def test_bionic_job_id_remains_distinct_from_comfy_prompt_id(self):
        row=self.m.record_job(dict(job_id='bionic-id',upstream_id='comfy-id',comfyui='http://127.0.0.1:8188',dispatch_status='running'))
        self.assertEqual(row['job_id'],'bionic-id')
        self.assertEqual(row['prompt_id'],'comfy-id')
        self.m.store.job(row)
        self.assertEqual(self.m.store.jobs()['items'][0]['job_id'],'bionic-id')
    def test_stale_dispatcher_record_cannot_resurrect_terminal_job(self):
        self.m.store.job(dict(self.row,status='completed',finished=123))
        saved=self.m.store.job(self.row)
        self.assertEqual(saved['status'],'completed');self.assertEqual(saved['finished'],123)
        self.assertFalse(saved['can_cancel'])
    def test_continuous_idle_and_no_progress_required_and_recovery(self):
        for now in range(0,61,10):self.tick(now)
        self.assertEqual(self.row['health'],'suspected_hang')
        self.tick(70);self.assertEqual(len(self.m.store.events()),1)
        self.m.bridge_current[(8188,'p')]['data']['value']=2
        self.tick(80);self.assertEqual(self.row['health'],'active')
        self.assertEqual(len(self.m.store.events()),2)
    def test_busy_gpu_missing_telemetry_waiting_and_observation_gap(self):
        for now in range(0,61,10):self.tick(now,load=90)
        self.assertEqual(self.row['health'],'no_progress')
        self.tick(500);self.assertEqual(self.row['health'],'active')
        self.m.bridge_current={};self.tick(1000)
        self.assertEqual(self.row['health'],'unknown')
        self.row['status']='waiting';self.tick(2000)
        self.assertEqual(self.row['health'],'waiting')
    def test_offline_is_not_hang_and_other_port_progress_does_not_reset(self):
        self.m.bridge_current[(8195,'p')]=dict(type='progress',data=dict(value=9,max=10))
        for now in range(0,61,10):self.tick(now)
        self.assertEqual(self.row['health'],'suspected_hang')
        self.row['live_confirmed']=False;self.tick(70)
        self.assertEqual(self.row['health'],'unknown');self.assertFalse(self.row['can_cancel'])
    def test_without_bridge_idle_is_suspicion_and_missing_gpu_is_unknown(self):
        self.m.bridge_current={}
        for now in range(0,61,10):self.tick(now)
        self.assertEqual(self.row['health'],'suspected_hang')
        self.assertIn('CPU',self.row['health_reason'])
        self.assertIsNone(self.row['no_progress_seconds'])
        self.m.assess_activity([self.row],[],70)
        self.assertEqual(self.row['health'],'unknown')


class CancelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.m=Monitor(self.tmp.name);self.sent=[]
        self.queue={'queue_running':[[1,'chosen',{},{}]],'queue_pending':[[2,'other',{},{}]]}
        self.accept=True;self.upstatus=200
        async def queue(r):return web.json_response(self.queue)
        async def cancel(r):
            self.sent.append((r.match_info['pid'],await r.json()))
            return web.json_response({'cancelled':self.accept},status=self.upstatus)
        app=web.Application();app.router.add_get('/queue',queue);app.router.add_post('/api/jobs/{pid}/cancel',cancel)
        self.upstream=TestServer(app);await self.upstream.start_server()
        self.port=self.upstream.port;self.m.settings['ports']=[self.port]
        self.row=dict(key='selected',prompt_id='chosen',port=str(self.port),status='running',model='Test')
        self.m.cache.update(updated=time.time(),jobs=[self.row]);self.m.store.job(self.row)
        async def idle(app):await asyncio.Event().wait()
        self.m.loop=idle
        self.client=TestClient(TestServer(make_app(self.m)));await self.client.start_server()
    async def asyncTearDown(self):
        await self.client.close();await self.upstream.close();self.tmp.cleanup()
    async def stop(self,key='selected',headers=None):
        return await self.client.post('/api/jobs/cancel',json={'key':key},headers=headers or {'X-GPU-Monitor':'1'})
    async def test_only_selected_job_targeted_and_duplicate_request_suppressed(self):
        self.assertEqual((await self.stop()).status,200)
        self.assertEqual(self.sent,[('chosen',{})])
        self.assertIn('cancel_requested_at',self.row)
        self.assertEqual(self.row['status'],'running')
        self.assertEqual((await self.stop()).status,200);self.assertEqual(len(self.sent),1)
        (Path(self.tmp.name)/'settings.json').write_text(json.dumps(self.m.settings),encoding='utf-8')
        reopened=Monitor(self.tmp.name)
        try:self.assertIn('selected',reopened.cancel_requests)
        finally:reopened.close()
        actions=(await (await self.client.get('/api/actions?key=selected')).json())['items']
        self.assertEqual(len(actions),1);self.assertEqual(actions[0]['state'],'accepted')
    async def test_waiting_bionic_cancel_is_durable_and_never_contacts_comfy(self):
        root=Path(self.tmp.name);(root/'jobs').mkdir();heartbeat(root)
        record=dict(job_id='pending',dispatch_status='waiting',comfyui=f'http://127.0.0.1:{self.port}')
        write_json(root/'jobs'/'pending.json',record)
        self.m.settings['bionic_path']=str(root)
        self.row=self.m.record_job(record);self.m.cache['jobs']=[self.row]
        self.assertEqual((await self.stop('bionic:pending')).status,200)
        self.assertEqual(self.sent,[])
        self.assertEqual(json.loads((root/'jobs'/'pending.json').read_text())['dispatch_status'],'cancelled')
        self.assertEqual(self.m.store.actions()[0]['state'],'cancelled')
    async def test_submission_won_race_uses_fresh_prompt_id(self):
        root=Path(self.tmp.name);(root/'jobs').mkdir();heartbeat(root)
        record=dict(job_id='pending',dispatch_status='waiting',comfyui=f'http://127.0.0.1:{self.port}')
        self.row=self.m.record_job(record);self.m.cache['jobs']=[self.row];self.m.settings['bionic_path']=str(root)
        write_json(root/'jobs'/'pending.json',dict(record,dispatch_status='running',upstream_id='chosen'))
        self.assertEqual((await self.stop('bionic:pending')).status,200)
        self.assertEqual(self.sent,[('chosen',{})]);self.assertEqual(self.m.store.actions()[0]['prompt_id'],'chosen')
    async def test_lost_response_is_not_repeated_or_reported_as_cancelled(self):
        with patch('service.ClientSession.post',side_effect=asyncio.TimeoutError):
            self.assertEqual((await self.stop()).status,200)
        self.assertEqual(self.m.store.actions()[0]['state'],'unknown')
        self.assertEqual((await self.stop()).status,200)
        async def fetch(session,port,path):
            return dict(queue_running=[],queue_pending=[]) if path=='/queue' else {}
        self.m.fetch=fetch;self.m.settings['bionic_path']=self.tmp.name
        with patch('service.gpu_stats',return_value=([],None)),patch('service.host_stats',return_value={'cpu':1,'ram_percent':1}),patch('service.process_stats',return_value=[]):
            await self.m.snapshot(None)
        self.assertEqual(self.m.store.actions()[0]['state'],'unconfirmed')
        self.assertEqual(self.m.store.jobs(status='cancelled')['total'],0)
    async def test_terminal_history_wins_over_accepted_cancellation(self):
        await self.stop()
        async def fetch(session,port,path):
            if path=='/queue':return dict(queue_running=[],queue_pending=[])
            if path.startswith('/history'):return {'chosen':dict(status=dict(completed=True,status_str='success',messages=[]))}
            return {}
        self.m.fetch=fetch;self.m.settings['bionic_path']=self.tmp.name
        with patch('service.gpu_stats',return_value=([],None)),patch('service.host_stats',return_value={'cpu':1,'ram_percent':1}),patch('service.process_stats',return_value=[]):
            await self.m.snapshot(None)
        self.assertEqual(self.m.store.actions()[0]['state'],'completed')
        self.assertEqual(self.m.store.jobs(status='cancelled')['total'],0)
    async def test_guard_stale_restored_missing_and_changed_queue(self):
        self.assertEqual((await self.stop(headers={'X-GPU-Monitor':'0'})).status,403)
        self.assertEqual((await self.stop(headers={'X-GPU-Monitor':'1','Origin':'https://evil.invalid'})).status,403)
        self.assertEqual((await self.stop('missing')).status,409)
        self.m.cache['updated']=time.time()-100;self.assertEqual((await self.stop()).status,409)
        self.m.cache['updated']=time.time();self.m.cache['restored_session']='archive'
        self.assertEqual((await self.stop()).status,409);self.m.cache.pop('restored_session')
        self.queue['queue_running']=[[1,'other',{},{}]]
        self.assertEqual((await self.stop()).status,409);self.assertEqual(self.sent,[])
    async def test_unsupported_or_false_does_not_claim_cancellation(self):
        self.upstatus=404;self.assertEqual((await self.stop()).status,409)
        self.upstatus=200;self.accept=False;self.assertEqual((await self.stop()).status,409)
        self.assertEqual(self.m.cancel_requests,{})
        self.assertNotIn('cancel_requested_at',self.row)
    async def test_pending_task_is_addressed_without_clearing_other_tasks(self):
        self.queue={'queue_running':[[1,'other',{},{}]],'queue_pending':[[2,'chosen',{},{}]]}
        self.row['status']='waiting'
        self.assertEqual((await self.stop()).status,200);self.assertEqual(self.sent,[('chosen',{})])
    async def test_cancellation_confirmed_only_after_queue_removal(self):
        await self.stop();self.queue['queue_running']=[]
        async def fetch(session,port,path):
            if path=='/queue':return self.queue
            return {}
        self.m.fetch=fetch;self.m.settings['bionic_path']=self.tmp.name
        with patch('service.gpu_stats',return_value=([],None)),patch('service.host_stats',return_value={'cpu':1,'ram_percent':1}),patch('service.process_stats',return_value=[]):
            await self.m.snapshot(None)
        self.assertEqual(self.m.store.jobs(status='cancelled')['total'],1)
        self.assertEqual(self.m.cancel_requests,{})

if __name__=='__main__':unittest.main()
