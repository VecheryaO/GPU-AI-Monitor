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
