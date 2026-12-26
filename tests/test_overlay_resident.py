import unittest
from unittest.mock import patch,Mock
import psutil
import nvidia_overlay as overlay
import ai_processes

class OverlayTests(unittest.TestCase):
    def test_only_exact_vendor_overlay_paths_allowed(self):
        self.assertTrue(overlay.allowed(r'C:\Program Files\NVIDIA Corporation\NVIDIA App\CEF\NVIDIA Overlay.exe'))
        for path in [r'C:\Temp\NVIDIA Overlay.exe',r'C:\Program Files\NVIDIA Corporation\Display.NvContainer\NVDisplay.Container.exe',r'C:\Program Files\NVIDIA Corporation\NVIDIA App\CEF\helper.exe']:
            self.assertFalse(overlay.allowed(path))
    def test_reused_pid_is_not_killed(self):
        process=Mock();process.create_time.return_value=2
        with patch.object(overlay,'scan',side_effect=[[dict(pid=42,created=1)],[]]),patch.object(overlay.psutil,'Process',return_value=process):
            overlay.close();process.kill.assert_not_called()
    def test_close_confirms_exit_without_killing_children(self):
        process=Mock();process.pid=42;process.create_time.return_value=1;process.exe.return_value=r'C:\Program Files\NVIDIA Corporation\NVIDIA App\CEF\NVIDIA Overlay.exe'
        with patch.object(overlay,'scan',side_effect=[[dict(pid=42,created=1)],[]]),patch.object(overlay.psutil,'Process',return_value=process),patch.object(overlay.psutil,'wait_procs'):
            result=overlay.close();self.assertEqual(result['killed_pids'],[42]);process.kill.assert_called_once();process.children.assert_not_called()
    def test_access_denied_is_reported(self):
        process=Mock();process.create_time.side_effect=psutil.AccessDenied(42)
        with patch.object(overlay,'scan',side_effect=[[dict(pid=42,created=1)],[dict(pid=42,created=1)]]),patch.object(overlay.psutil,'Process',return_value=process):
            result=overlay.close();self.assertTrue(result['errors']);self.assertTrue(result['remaining'])

class ResidentTests(unittest.TestCase):
    def test_memory_only_ai_process_found_and_normal_app_excluded(self):
        memory=dict(items=[dict(pid=42,created=1,gpu_dedicated_bytes=4096),dict(pid=43,created=1,gpu_dedicated_bytes=8000)])
        def spec(p):return dict(pid=p.pid,created=1,exe='llama-server.exe' if p.pid==42 else 'chrome.exe',args=['llama-server.exe','--model','models/qwen.gguf'] if p.pid==42 else ['chrome.exe'])
        with patch.object(ai_processes,'can_query_memory',return_value=True),patch.object(ai_processes.psutil,'Process',side_effect=lambda pid:Mock(pid=pid)),patch.object(ai_processes,'identity',side_effect=spec),patch.object(ai_processes,'framework',return_value=None):
            rows=ai_processes.scan([],memory)
            self.assertEqual(len(rows),1);self.assertEqual(rows[0]['model'],'qwen.gguf');self.assertEqual(rows[0]['memory_bytes'],4096)
    def test_stale_memory_not_attributed_to_reused_pid(self):
        spec=dict(pid=42,created=2,exe='llama-server.exe',args=['llama-server.exe'])
        with patch.object(ai_processes,'can_query_memory',return_value=True),patch.object(ai_processes.psutil,'Process'),patch.object(ai_processes,'identity',return_value=spec):
            self.assertIsNone(ai_processes.scan([dict(pid=42)],dict(items=[dict(pid=42,created=1,gpu_dedicated_bytes=4096)]))[0]['memory_bytes'])
