"""Process RAM and Windows GPU memory accounting (all adapters, read only)."""
import ctypes
from ctypes import wintypes as w
from functools import lru_cache
import os
import re
import time
import psutil

_kernel32=None


def can_query_memory(pid):
    """Avoid psutil's costly system-wide fallback once per protected process.

    Open only query/read rights, never request debug privileges. Denied RAM
    stays unknown; GPU accounting from Windows counters remains available.
    https://learn.microsoft.com/en-us/windows/win32/procthread/process-security-and-access-rights
    """
    if os.name!='nt': return True
    global _kernel32
    if _kernel32 is None:
        api=ctypes.WinDLL('kernel32',use_last_error=True)
        api.OpenProcess.argtypes=[ctypes.c_ulong,ctypes.c_int,ctypes.c_ulong]
        api.OpenProcess.restype=ctypes.c_void_p
        api.CloseHandle.argtypes=[ctypes.c_void_p]
        api.CloseHandle.restype=ctypes.c_int
        _kernel32=api
    handle=_kernel32.OpenProcess(0x0400|0x0010,False,pid)
    if not handle:return False
    _kernel32.CloseHandle(handle)
    return True


def aggregate_gpu_instances(counters):
    result={}
    for field,values in counters.items():
        seen=set()
        for name,value in values:
            match=re.match(r'pid_(\d+)_',name)
            if not match or name in seen or value<0: continue
            seen.add(name); pid=int(match.group(1))
            row=result.setdefault(pid,{})
            row[field]=row.get(field,0)+value
            luid=re.search(r'luid_0x([0-9a-f]+)_0x([0-9a-f]+)',name,re.I)
            if luid:
                uid=str((int(luid[1],16)<<32)|int(luid[2],16))
                adapter=row.setdefault('gpu_by_adapter',{}).setdefault(uid,{})
                adapter[field]=adapter.get(field,0)+value
    return result


# ctypes keeps pointer types alive. Defining these classes on each poll
# would retain a new Item, CounterValue and ValueUnion every ten seconds.
class ValueUnion(ctypes.Union):
    _fields_=[('large',ctypes.c_longlong),('double',ctypes.c_double)]

class CounterValue(ctypes.Structure):
    _fields_=[('status',w.DWORD),('value',ValueUnion)]

class Item(ctypes.Structure):
    _fields_=[('name',w.LPWSTR),('value',CounterValue)]

ItemPointer=ctypes.POINTER(Item)

@lru_cache(maxsize=1)
def _pdh():
    pdh=ctypes.WinDLL('pdh.dll')
    signatures={
        'PdhOpenQueryW':([w.LPCWSTR,ctypes.c_size_t,ctypes.POINTER(ctypes.c_void_p)],w.DWORD),
        'PdhAddEnglishCounterW':([ctypes.c_void_p,w.LPCWSTR,ctypes.c_size_t,ctypes.POINTER(ctypes.c_void_p)],w.DWORD),
        'PdhCollectQueryData':([ctypes.c_void_p],w.DWORD),
        'PdhGetFormattedCounterArrayW':([ctypes.c_void_p,w.DWORD,ctypes.POINTER(w.DWORD),ctypes.POINTER(w.DWORD),ctypes.c_void_p],w.DWORD),
        'PdhCloseQuery':([ctypes.c_void_p],w.DWORD)}
    for name,(args,result) in signatures.items():
        fn=getattr(pdh,name);fn.argtypes=args;fn.restype=result
    return pdh


def windows_gpu_memory():
    if os.name!='nt': return {},'Учёт видеопамяти процессов доступен в Windows.'
    pdh=_pdh()
    query=ctypes.c_void_p()
    if pdh.PdhOpenQueryW(None,0,ctypes.byref(query)): return {},'Счётчики памяти GPU недоступны.'
    try:
        handles={}
        for field,counter in [('gpu_dedicated_bytes','Dedicated Usage'),('gpu_shared_bytes','Shared Usage')]:
            handle=ctypes.c_void_p()
            status=pdh.PdhAddEnglishCounterW(query,'\\GPU Process Memory(*)\\'+counter,0,ctypes.byref(handle))
            if status: return {},'Windows не предоставила счётчики памяти GPU.'
            handles[field]=handle
        if pdh.PdhCollectQueryData(query): return {},'Не удалось прочитать память GPU.'
        time.sleep(.05)
        if pdh.PdhCollectQueryData(query): return {},'Не удалось обновить память GPU.'
        counters={}
        for field,handle in handles.items():
            size=w.DWORD();count=w.DWORD()
            status=pdh.PdhGetFormattedCounterArrayW(handle,0x400,ctypes.byref(size),ctypes.byref(count),None)
            if status!=0x800007D2 or not size.value: return {},'Windows не вернула данные о памяти GPU.'
            buffer=ctypes.create_string_buffer(size.value)
            if pdh.PdhGetFormattedCounterArrayW(handle,0x400,ctypes.byref(size),ctypes.byref(count),buffer):
                return {},'Не удалось прочитать детализацию памяти GPU.'
            items=ctypes.cast(buffer,ItemPointer)
            counters[field]=[(items[i].name,int(items[i].value.value.large)) for i in range(count.value)
                             if items[i].value.status in (0,1)]
        return aggregate_gpu_instances(counters),None
    finally:pdh.PdhCloseQuery(query)


def process_memory_stats():
    try: gpu,error=windows_gpu_memory()
    except (OSError,AttributeError,ValueError): gpu,error={},'Учёт памяти GPU недоступен.'
    rows={}
    for process in psutil.process_iter(['pid'],ad_value=None):
        try:
            pid=process.info['pid']
            if pid==0: continue
            info=process.as_dict(['pid','name','memory_info','create_time'],ad_value=None) if can_query_memory(pid) else dict(pid=pid)
            memory=info.get('memory_info')
            rows[pid]=dict(pid=pid,name=info.get('name') or 'Недоступно',created=info.get('create_time'),
                           ram_bytes=memory.rss if memory else None,
                           private_bytes=getattr(memory,'private',None) if memory else None,
                           gpu_dedicated_bytes=gpu.get(pid,{}).get('gpu_dedicated_bytes',None if error else 0),
                           gpu_shared_bytes=gpu.get(pid,{}).get('gpu_shared_bytes',None if error else 0),
                           gpu_by_adapter=gpu.get(pid,{}).get('gpu_by_adapter',{}))
        except (psutil.Error,OSError):continue
    for pid,values in gpu.items():
        if pid not in rows: rows[pid]=dict(pid=pid,name='Завершён или недоступен',ram_bytes=None,private_bytes=None,**values)
    return dict(updated=time.time(),scope='all_adapters',gpu_error=error,
                items=sorted(rows.values(),key=lambda r:r.get('ram_bytes') or 0,reverse=True))
