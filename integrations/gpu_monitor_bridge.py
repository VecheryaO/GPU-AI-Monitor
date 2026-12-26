"""Optional ComfyUI custom node: read-only progress stream for GPU Monitor.

Copy this file into ComfyUI/custom_nodes and restart that ComfyUI when idle.
It does not reuse client IDs, consume WebSocket messages or mutate the queue.
"""
from collections import deque
import copy
import threading
import time
from aiohttp import web
from server import PromptServer

NODE_CLASS_MAPPINGS={}
NODE_DISPLAY_NAME_MAPPINGS={}
_events=deque(maxlen=4000)
_lock=threading.Lock()
_sequence=0
_prompt=None
_instance=PromptServer.instance
_original=_instance.send_sync

def send_sync(event,data,sid=None):
    global _sequence,_prompt
    # Telemetry must never prevent ComfyUI from delivering the original event.
    try:
        if isinstance(data,dict) and event in ('execution_start','executing','progress','execution_error','execution_success','execution_interrupted'):
            payload=copy.deepcopy(data)
            with _lock:
                if event=='execution_start': _prompt=payload.get('prompt_id')
                if not payload.get('prompt_id') and _prompt: payload['prompt_id']=_prompt
                _sequence+=1
                _events.append(dict(seq=_sequence,type=event,data=payload,ts=time.time()))
                if event in ('execution_success','execution_error','execution_interrupted') or (event=='executing' and payload.get('node') is None): _prompt=None
    except Exception:
        pass
    return _original(event,data,sid)

if not getattr(_instance,'_gpu_monitor_bridge',False):
    _instance.send_sync=send_sync
    _instance._gpu_monitor_bridge=True

    @_instance.routes.get('/gpu-monitor/events')
    async def events(request):
        if request.remote not in ('127.0.0.1','::1'): raise web.HTTPForbidden()
        try: after=int(request.query.get('after','0'))
        except ValueError: raise web.HTTPBadRequest()
        with _lock:
            # A restarted service has a smaller sequence: replay its current ring.
            rows=[e for e in _events if e['seq']>after or after>_sequence]
            return web.json_response(dict(events=rows,last=_sequence),headers={'Cache-Control':'no-store'})
