import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import psutil
from aiohttp import ClientSession,ClientTimeout
from aiohttp.test_utils import TestClient,TestServer
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from service import Monitor,make_app

HELPER='''import argparse,json,time
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('--port',type=int);a=p.parse_args()
state=Path(__file__).with_name('boot.txt');boot=int(state.read_text())+1 if state.exists() else 0;state.write_text(str(boot))
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*a):pass
 def do_GET(self):
  if self.path=='/queue' and boot==0:time.sleep(30)
  body=json.dumps({'queue_running':[],'queue_pending':[]} if self.path=='/queue' else {'ready':True}).encode()
  self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers()
  try:self.wfile.write(body)
  except OSError:pass
ThreadingHTTPServer(('127.0.0.1',a.port),Handler).serve_forever()
'''


class ForceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.script=self.root/'ComfyUI'/'main.py'
        self.script.parent.mkdir();self.script.write_text(HELPER,encoding='utf-8')
        sock=socket.socket();sock.bind(('127.0.0.1',0));self.port=sock.getsockname()[1];sock.close()
        self.processes=[];self.process=await self.spawn()
        self.m=Monitor(self.root/'data');self.m.settings['ports']=[self.port];self.m.settings['bionic_path']=str(self.root)
        self.row=dict(key='test:chosen',job_id='chosen-job',prompt_id='chosen',port=str(self.port),status='running',model='Isolated test')
        self.m.cache.update(updated=time.time(),jobs=[self.row]);self.m.store.job(self.row)
        async def idle(app):await asyncio.Event().wait()
        self.m.loop=idle;self.client=TestClient(TestServer(make_app(self.m)));await self.client.start_server()
    async def spawn(self):
        process=subprocess.Popen([sys.executable,str(self.script),'--port',str(self.port)],cwd=self.root,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0));self.processes.append(process)
        async with ClientSession(timeout=ClientTimeout(total=.3),trust_env=False) as session:
            for _ in range(100):
                try:
                    async with session.get(f'http://127.0.0.1:{self.port}/system_stats') as response:
                        if response.status==200:return process
                except Exception:pass
                await asyncio.sleep(.03)
        self.fail('Isolated test server did not start')
    async def asyncTearDown(self):
        # Include any replacement listener launched by the controller.
        for connection in psutil.net_connections(kind='tcp'):
            if connection.status==psutil.CONN_LISTEN and connection.laddr.port==self.port and connection.pid:
                p=psutil.Process(connection.pid)
                if str(self.script) in p.cmdline():p.kill();p.wait(3)
        for p in self.processes:
            if p.poll() is None:p.kill()
            p.wait(3)
        for p in self.m.executors.children:p.poll()
        await self.client.close();self.tmp.cleanup()
    async def preview(self,operation='kill',**kwargs):
        body=dict(operation=operation,**kwargs)
        if operation=='kill':body.setdefault('key',self.row['key'])
        else:body.setdefault('port',self.port)
        return await self.client.post('/api/executors/preview',json=body,headers={'X-GPU-Monitor':'1'})
    async def execute(self,token,headers=None):
        return await self.client.post('/api/executors/execute',json={'token':token},headers=headers or {'X-GPU-Monitor':'1'})
    async def test_direct_job_kill_without_fifo_uses_verified_executor(self):
        self.m.settings['bionic_path']=''
        headers={'X-GPU-Monitor':'1'}
        body={'operation':'kill','key':self.row['key']}
        plan=await (await self.client.post('/api/jobs/preview',json=body,headers=headers)).json()
        self.assertEqual(plan['pid'],self.process.pid)
        self.assertIsNone(self.process.poll())
        result=await self.client.post('/api/jobs/execute',json=dict(token=plan['token'],route=plan['job_route']),headers=headers)
        self.assertEqual(result.status,200,await result.text())
        self.assertIsNotNone(self.process.poll())

    async def test_disappeared_job_cannot_stop_unresponsive_service(self):
        plan=await (await self.preview()).json()
        self.m.cache['jobs']=[]
        result=await self.execute(plan['token'])
        self.assertEqual(result.status,409)
        self.assertIsNone(self.process.poll())
        self.assertFalse(self.m.executor_busy)

    async def test_hung_http_is_killed_without_waiting_for_node_or_ack(self):
        plan=await (await self.preview()).json();self.assertEqual(plan['pid'],self.process.pid)
        self.assertTrue(self.process.poll() is None)  # Preview never kills.
        began=time.monotonic();response=await self.execute(plan['token'])
        self.assertEqual(response.status,200,await response.text());self.assertLess(time.monotonic()-began,4)
        self.assertIsNotNone(self.process.poll());self.assertEqual(self.m.store.actions()[0]['state'],'force_killed')
        self.assertEqual(self.m.store.jobs(status='cancelled')['total'],1)
        self.assertEqual((await self.execute(plan['token'])).status,400)
    async def test_restart_kills_hung_server_and_confirms_new_listener(self):
        plan=await (await self.preview('restart')).json();old_pid=self.process.pid
        response=await self.execute(plan['token']);self.assertEqual(response.status,200,await response.text())
        self.assertIsNotNone(self.process.poll());self.assertEqual(self.m.store.actions()[0]['state'],'restarted')
        found,_=self.m.executors.discover([self.port]);self.assertNotEqual(found[self.port]['pid'],old_pid)
    async def test_changed_pid_is_never_killed_under_old_confirmation(self):
        plan=await (await self.preview()).json();self.process.kill();self.process.wait(3)
        replacement=await self.spawn();response=await self.execute(plan['token'])
        self.assertEqual(response.status,409);self.assertIsNone(replacement.poll())
    async def test_saved_launcher_recovers_stopped_server_after_monitor_restart(self):
        await self.m.executor_preview('restart',port=self.port)
        self.process.kill();self.process.wait(3)
        from executor_control import Executors
        self.m.executors=Executors(self.root/'data')
        plan=await (await self.preview('restart')).json();self.assertIsNone(plan['pid'])
        response=await self.execute(plan['token']);self.assertEqual(response.status,200,await response.text())
        self.assertEqual(self.m.store.actions()[0]['state'],'restarted')
    async def test_local_guards_archive_expired_token_and_unknown_port(self):
        response=await self.client.post('/api/executors/preview',json={'operation':'kill','key':self.row['key']})
        self.assertEqual(response.status,403)
        self.m.cache['restored_session']='old';self.assertEqual((await self.preview()).status,400)
        self.m.cache.pop('restored_session');self.assertEqual((await self.preview('restart',port=1)).status,400)
        plan=await (await self.preview()).json();self.m.force_tokens[plan['token']]['expires']=0
        self.assertEqual((await self.execute(plan['token'])).status,400);self.assertIsNone(self.process.poll())
    async def test_unknown_listener_and_finished_task_are_not_killed(self):
        with patch('executor_control.launch_spec',side_effect=ValueError('not ComfyUI')):
            self.assertEqual((await self.preview()).status,400)
        self.assertIsNone(self.process.poll())
        self.row['status']='completed';self.assertEqual((await self.preview()).status,400)
    async def test_monitor_restart_marks_interrupted_control_unconfirmed_without_repeating(self):
        self.m.store.action(self.row,'restarting','starting')
        reopened=Monitor(self.root/'data')
        try:
            self.assertEqual(reopened.store.actions()[0]['state'],'unconfirmed')
            self.assertIsNone(self.process.poll())
        finally:reopened.close()
    async def test_task_finished_after_confirmation_does_not_kill_next_job(self):
        plan=await (await self.preview()).json()
        async def fetch(*args):return dict(queue_running=[[0,'next-job']],queue_pending=[])
        with patch.object(self.m,'fetch',fetch):response=await self.execute(plan['token'])
        self.assertEqual(response.status,409);self.assertIsNone(self.process.poll())
    async def test_only_upstream_records_of_killed_service_are_closed(self):
        jobs=self.root/'jobs';jobs.mkdir()
        rows=[dict(job_id='up',upstream_id='chosen',dispatch_status='running',comfyui=f'http://127.0.0.1:{self.port}'),
              dict(job_id='waiting',dispatch_status='waiting',comfyui=f'http://127.0.0.1:{self.port}'),
              dict(job_id='other',upstream_id='other',dispatch_status='running',comfyui='http://127.0.0.1:1234')]
        for row in rows:(jobs/(row['job_id']+'.json')).write_text(json.dumps(row),encoding='utf-8')
        plan=await (await self.preview()).json();self.assertEqual((await self.execute(plan['token'])).status,200)
        self.assertEqual(json.loads((jobs/'up.json').read_text(encoding='utf-8'))['dispatch_status'],'cancelled')
        self.assertEqual(json.loads((jobs/'waiting.json').read_text(encoding='utf-8'))['dispatch_status'],'waiting')
        self.assertEqual(json.loads((jobs/'other.json').read_text(encoding='utf-8'))['dispatch_status'],'running')


@unittest.skipUnless(os.name=='nt','Windows singleton lock')
class DispatcherTests(unittest.TestCase):
    def test_worker_paused_under_singleton_lock_and_resumed_without_touching_jobs(self):
        from executor_control import DispatcherPause,_launched_dispatchers
        code='''import os,time,msvcrt
from pathlib import Path
root=Path(__file__).parent
lock=(root/'generation-queue.lock').open('a+b');lock.seek(0);lock.write(b'0');lock.flush();lock.seek(0)
try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
except OSError:raise SystemExit(0)
(root/'worker-pid').write_text(str(os.getpid()))
while True:time.sleep(.1)
'''
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);script=root/'queue_worker.py';script.write_text(code);job=root/'pending.json';job.write_text('preserved')
            first=subprocess.Popen([sys.executable,str(script)],cwd=root,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            pause=DispatcherPause(root)
            try:
                deadline=time.monotonic()+5
                while not (root/'worker-pid').exists() and time.monotonic()<deadline:time.sleep(.02)
                self.assertTrue((root/'worker-pid').exists());pause.pause();self.assertIsNotNone(first.poll())
                second=subprocess.Popen([sys.executable,str(script)],cwd=root,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                self.assertEqual(second.wait(3),0);self.assertEqual((root/'worker-pid').read_text(),str(first.pid))
                pause.resume();deadline=time.monotonic()+5
                while (root/'worker-pid').read_text()==str(first.pid) and time.monotonic()<deadline:time.sleep(.02)
                self.assertNotEqual((root/'worker-pid').read_text(),str(first.pid));self.assertEqual(job.read_text(),'preserved')
            finally:
                pause.resume()
                for p in psutil.process_iter(['cmdline']):
                    try:
                        if str(script) in (p.info['cmdline'] or []):p.kill();p.wait(3)
                    except psutil.NoSuchProcess:pass
                if first.poll() is None:first.kill()
                first.wait(3)
                for p in _launched_dispatchers:p.poll()
