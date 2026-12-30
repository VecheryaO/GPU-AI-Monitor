import errno
import io
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import soak


class SoakStorageTests(unittest.TestCase):
    def test_clock_adjustment_does_not_shorten_run_and_gpu_loss_fails(self):
        for present in (True,False):
            with tempfile.TemporaryDirectory() as folder:
                args=SimpleNamespace(output=folder,seconds=30,interval=10,url='http://127.0.0.1:8799',port=8799,version=soak.VERSION,channel=soak.CHANNEL,log=None,gpu='test')
                now=[0]
                def advance(seconds):now[0]+=seconds
                clock=SimpleNamespace(time=lambda:1700000000+now[0]+(600 if now[0]>=10 else 0),
                                      monotonic=lambda:now[0],sleep=advance,perf_counter=time.perf_counter)
                def response(*a,**kw):
                    gpu=[dict(name='test')] if present or now[0]!=20 else []
                    return io.BytesIO(json.dumps(dict(app_id='ai.gpu-monitor',version=soak.VERSION,channel=soak.CHANNEL,updated=clock.time(),sample_age_seconds=1,gpus=gpu)).encode())
                proc=SimpleNamespace(pid=123,is_running=lambda:True,memory_info=lambda:SimpleNamespace(rss=100),cpu_percent=lambda:0)
                with patch('soak.time',clock),patch('soak.collector',return_value=proc),patch('soak.urllib.request.build_opener',return_value=SimpleNamespace(open=response)):
                    soak.run(args)
                summary=json.loads((Path(folder)/'summary.json').read_text(encoding='utf-8'))
                self.assertEqual(summary['elapsed_seconds'],30)
                self.assertEqual(summary['samples'],4)
                self.assertEqual(summary['passed'],present)
                if not present:self.assertEqual(summary['recent_incidents'][0]['kind'],'gpu_missing')

    def test_full_disk_does_not_kill_observer_or_turn_failed_run_into_pass(self):
        with tempfile.TemporaryDirectory() as folder:
            args=SimpleNamespace(output=folder,seconds=.08,interval=.01,url='http://127.0.0.1:8799',port=8799,version=soak.VERSION,channel=soak.CHANNEL,log=None)
            original=Path.open;failed=set()
            def open_file(path,*a,**kw):
                if path.name in ('summary.tmp','samples.jsonl','incidents.jsonl') and path.name not in failed:
                    failed.add(path.name);raise OSError(errno.ENOSPC,'No space left on device')
                return original(path,*a,**kw)
            def response(*a,**kw):
                return io.BytesIO(json.dumps(dict(app_id='ai.gpu-monitor',version=soak.VERSION,channel=soak.CHANNEL,updated=time.time(),jobs=[],gpus=[])).encode())
            process=SimpleNamespace(pid=123,is_running=lambda:True,memory_info=lambda:SimpleNamespace(rss=100),cpu_percent=lambda:0)
            with patch('soak.collector',return_value=process),patch('soak.urllib.request.build_opener',return_value=SimpleNamespace(open=response)),patch.object(Path,'open',open_file):
                soak.run(args)
            summary=json.loads((Path(folder)/'summary.json').read_text())
            self.assertEqual(summary['status'],'completed');self.assertFalse(summary['passed'])
            self.assertGreater(summary['error_count'],0)
            self.assertTrue(any(e['kind']=='storage_error' for e in summary['recent_incidents']))
            self.assertEqual(failed,{'summary.tmp','samples.jsonl','incidents.jsonl'})
