import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch,Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from process_memory import aggregate_gpu_instances,process_memory_stats


class ProcessMemoryTests(unittest.TestCase):
    def test_queries_reuse_counter_layout_and_close_every_handle(self):
        import ctypes
        import process_memory as pm
        pdh=Mock()
        pdh.PdhOpenQueryW.return_value=0
        pdh.PdhAddEnglishCounterW.return_value=0
        pdh.PdhCollectQueryData.return_value=0
        sample=pm.Item()
        sample.name='pid_7_fake'
        sample.value.value.large=123
        def fill(handle,fmt,size,count,buf):
            size._obj.value=ctypes.sizeof(sample)
            count._obj.value=1
            if buf is None:return 0x800007D2
            ctypes.memmove(buf,ctypes.byref(sample),ctypes.sizeof(sample))
            return 0
        pdh.PdhGetFormattedCounterArrayW.side_effect=fill
        with patch('process_memory.os.name','nt'),patch('process_memory._pdh',return_value=pdh),patch('process_memory.time.sleep'),patch('process_memory.ctypes.cast',wraps=ctypes.cast) as cast:
            for _ in range(10):
                rows,error=pm.windows_gpu_memory()
                self.assertIsNone(error)
                self.assertEqual(rows[7]['gpu_shared_bytes'],123)
            self.assertEqual({call.args[1] for call in cast.call_args_list},{pm.ItemPointer})
        self.assertEqual(pdh.PdhCloseQuery.call_count,10)

    def test_adapter_luid_preserves_discrete_and_integrated_totals(self):
        data=aggregate_gpu_instances({'gpu_dedicated_bytes':[('pid_7_luid_0x00000000_0x0000ee68_phys_0',10),('pid_7_luid_0x00000000_0x00010508_phys_0',20)]})[7]
        self.assertEqual(data['gpu_by_adapter']['61032']['gpu_dedicated_bytes'],10)
        self.assertEqual(data['gpu_by_adapter']['66824']['gpu_dedicated_bytes'],20)
        self.assertEqual(data['gpu_dedicated_bytes'],30)
    def test_multiple_adapters_deduplicated_and_shared_separate(self):
        data=aggregate_gpu_instances({
            'gpu_dedicated_bytes':[('pid_7_luid_A_phys_0',10),('pid_7_luid_A_phys_0',10),('pid_7_luid_B_phys_0',20),('pid_9_luid_A_phys_0',4),('_Total',100)],
            'gpu_shared_bytes':[('pid_7_luid_A_phys_0',3)]})
        self.assertEqual(data[7],{'gpu_dedicated_bytes':30,'gpu_shared_bytes':3})
        self.assertEqual(data[9]['gpu_dedicated_bytes'],4)
    def test_permissions_missing_process_and_zero_are_distinct(self):
        rows=[SimpleNamespace(info=dict(pid=5),as_dict=Mock(return_value=dict(pid=5,name='python.exe',memory_info=SimpleNamespace(rss=500,private=800),create_time=12))),
              SimpleNamespace(info=dict(pid=6),as_dict=Mock(return_value=dict(pid=6,name=None,memory_info=None,create_time=None)))]
        with patch('process_memory.can_query_memory',return_value=True),patch('process_memory.windows_gpu_memory',return_value=({5:{'gpu_dedicated_bytes':100,'gpu_shared_bytes':20},9:{'gpu_dedicated_bytes':30}},None)),patch('process_memory.psutil.process_iter',return_value=rows):
            result=process_memory_stats();data={p['pid']:p for p in result['items']}
        self.assertEqual(data[5]['ram_bytes'],500)
        self.assertEqual(data[5]['gpu_shared_bytes'],20)
        self.assertIsNone(data[6]['ram_bytes']);self.assertEqual(data[6]['gpu_dedicated_bytes'],0)
        self.assertIsNone(data[9]['ram_bytes']);self.assertEqual(result['scope'],'all_adapters')
        with patch('process_memory.can_query_memory',return_value=True),patch('process_memory.windows_gpu_memory',return_value=({},'No access')),patch('process_memory.psutil.process_iter',return_value=rows):
            result=process_memory_stats()
        self.assertIsNone(result['items'][0]['gpu_dedicated_bytes'])
        self.assertEqual(result['items'][0]['ram_bytes'],500)
    def test_protected_process_never_triggers_expensive_memory_fallback(self):
        process=SimpleNamespace(info=dict(pid=5),as_dict=Mock(side_effect=AssertionError('Must not query protected process')))
        with patch('process_memory.can_query_memory',return_value=False),patch('process_memory.windows_gpu_memory',return_value=({5:{'gpu_dedicated_bytes':100}},None)),patch('process_memory.psutil.process_iter',return_value=[process]):
            result=process_memory_stats()['items'][0]
        process.as_dict.assert_not_called()
        self.assertIsNone(result['ram_bytes']);self.assertEqual(result['gpu_dedicated_bytes'],100)

if __name__=='__main__':unittest.main()
