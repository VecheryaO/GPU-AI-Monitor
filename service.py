"""GPU Monitor: durable monitoring and explicit, targeted task cancellation."""
import argparse
import asyncio
import contextlib
import csv
import hashlib
from datetime import datetime
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import subprocess
import sys
import time
import zipfile
import secrets
from urllib.parse import quote
sys.path.insert(0,str(Path(__file__).resolve().parent))
from aiohttp import ClientSession, ClientTimeout, ClientError, web
import psutil
from energy import EnergyMeter, read_json
from energy_history import EnergyHistory
from storage import Store, signature, csv_text
from process_memory import process_memory_stats
from bionic_control import available as bionic_available, cancel_waiting
from bionic_control import job_path,job_lock,write_json
from executor_control import Executors,DispatcherPause
import desktop_gpu
from windows_work import WorkSampler,app_path
from gpu_preferences import Preferences,candidates
from data_paths import default_data_dir,migrate_legacy
import queue_jobs
import ai_processes
import nvidia_overlay
from job_control import JobControls

from version import VERSION, CHANNEL
APP_ID='ai.gpu-monitor'
ROOT=Path(__file__).resolve().parent
ACTIVE={'waiting','starting','running'}
DEFAULTS=dict(bionic_path='', ports=[], interval=2,
 tariff=None,currency='₽',tariff_until='',temperature_threshold=85,vram_threshold=95,alert_duration=30,
 notifications=True,quiet=False,theme='system',output_path='',stall_seconds=300,monitor_gpu='system')

def numeric(v):
    try:
        n=float(v)
        return n if math.isfinite(n) and n>=0 else None
    except (ValueError,TypeError): return None

def atomic_json(path,data):
    tmp=path.with_suffix('.tmp'); tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8'); tmp.replace(path)

def validate_settings(data,current):
    if not isinstance(data,dict) or set(data)-set(DEFAULTS): raise ValueError('Неизвестные настройки')
    result=dict(current); result.update(data)
    for name,lo,hi in [('interval',1,30),('tariff',0,100000),('temperature_threshold',30,120),('vram_threshold',1,100),('alert_duration',5,3600),('stall_seconds',60,7200)]:
        n=result[name]
        if name=='tariff' and n is None:continue
        if isinstance(n,bool) or not isinstance(n,(int,float)) or not math.isfinite(n) or not lo<=n<=hi: raise ValueError('Недопустимое значение: '+name)
    if not isinstance(result['ports'],list) or len(result['ports'])>16 or any(type(p) is not int or not 1024<=p<=65535 for p in result['ports']): raise ValueError('Порты: 1024–65535, максимум 16')
    result['ports']=list(dict.fromkeys(result['ports']))
    if result['theme'] not in ('system','dark','light'): raise ValueError('Неизвестная тема')
    if result['monitor_gpu'] not in ('system','power_saving','high_performance'):raise ValueError('Неизвестное предпочтение GPU окна')
    for field in ('notifications','quiet'):
        if type(result[field]) is not bool: raise ValueError('Ожидается переключатель: '+field)
    for field in ('bionic_path','output_path','currency','tariff_until'):
        if not isinstance(result[field],str) or len(result[field])>2048: raise ValueError('Неверное поле: '+field)
    for field in ('bionic_path','output_path'):
        result[field]=result[field].strip()
    if len(result['currency'])>8: raise ValueError('Слишком длинное обозначение валюты')
    if result['tariff_until']: datetime.strptime(result['tariff_until'],'%Y-%m-%d')
    return result

def gpu_stats():
    fields=('uuid','name','load','memory_used','memory_total','temperature','power','power_limit','fan','clock','pstate')
    query='uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit,fan.speed,clocks.current.graphics,pstate'
    try:
        run=subprocess.run(['nvidia-smi','--query-gpu='+query,'--format=csv,noheader,nounits'],capture_output=True,text=True,timeout=4,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if run.returncode: raise RuntimeError('nvidia-smi: код '+str(run.returncode))
        result=[]
        for row in csv.reader(io.StringIO(run.stdout)):
            if len(row)!=len(fields): continue
            g=dict(zip(fields,[v.strip() for v in row]))
            for k in fields[2:-1]: g[k]=numeric(g[k])
            result.append(g)
        if not result: raise RuntimeError('Драйвер не вернул видеокарты NVIDIA')
        return result,None
    except (OSError,subprocess.TimeoutExpired,RuntimeError) as e: return [],str(e)

def host_stats(output_path):
    ram=psutil.virtual_memory()
    data=dict(cpu=psutil.cpu_percent(interval=.1),ram_percent=ram.percent,ram_used=ram.used,ram_total=ram.total)
    try:
        disk=psutil.disk_usage(output_path); data.update(disk_free=disk.free,disk_total=disk.total)
    except OSError: data.update(disk_free=None,disk_total=None)
    return data

def process_stats():
    result=[]
    try:
        run=subprocess.run(['nvidia-smi','--query-compute-apps=gpu_uuid,pid,process_name,used_gpu_memory','--format=csv,noheader,nounits'],capture_output=True,text=True,timeout=4,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        for row in csv.reader(io.StringIO(run.stdout)):
            if len(row)!=4 or not row[1].strip().isdigit(): continue
            uid,pid,name,memory=[v.strip() for v in row]
            service=None
            if Path(name).name.lower() in ('python.exe','pythonw.exe'):
                try:
                    listeners=[c.laddr.port for c in psutil.Process(int(pid)).net_connections(kind='tcp') if c.status==psutil.CONN_LISTEN]
                    service=listeners
                except (psutil.Error,OSError): pass
            result.append(dict(uuid=uid,pid=int(pid),name=Path(name).name,memory=numeric(memory),listening_ports=service))
    except (OSError,subprocess.TimeoutExpired): pass
    return result

def describe(graph):
    models=[]; prefix=''; caption=''
    for node in (graph or {}).values():
        if not isinstance(node,dict): continue
        inp=node.get('inputs',{})
        for key in ('unet_name','ckpt_name','model_name'):
            if isinstance(inp.get(key),str): models.append(inp[key])
        if isinstance(inp.get('filename_prefix'),str): prefix=inp['filename_prefix']
        for key in ('prompt','tags','text'):
            if isinstance(inp.get(key),str) and inp[key] and not caption: caption=inp[key][:2000]
    return ', '.join(dict.fromkeys(models)) or 'ComfyUI',prefix,caption

def fingerprint(record):
    return hashlib.sha256(json.dumps(record,sort_keys=True,default=str).encode()).digest()


class RecordIndex:
    def __init__(self): self.cache={}
    def read(self,root):
        if not root:
            self.cache.clear()
            return []
        records=[]; present=set()
        for path in (Path(root)/'jobs').glob('*.json'):
            try:
                st=path.stat(); stamp=(st.st_mtime_ns,st.st_size); present.add(path)
                if self.cache.get(path,(None,))[0]!=stamp: self.cache[path]=(stamp,read_json(path))
                r=self.cache[path][1]
                if isinstance(r,dict) and r.get('dispatch_status') in ACTIVE|{'completed','error','cancelled'}: records.append(r)
            except OSError: continue
        for missing in set(self.cache)-present: del self.cache[missing]
        return records

class Monitor:
    def __init__(self,data_dir):
        self.data_dir=Path(data_dir); self.data_dir.mkdir(parents=True,exist_ok=True)
        self.settings=validate_settings(read_json(self.data_dir/'settings.json') or {},DEFAULTS)
        self.store=Store(self.data_dir/'monitor.sqlite3')
        energy_file=self.data_dir/'daily-energy.json'
        self.energy=EnergyMeter(energy_file); self.gpu_energy={}; self.peaks={}; self.index=RecordIndex(); self.first_seen={}
        self.energy_history=EnergyHistory(self.store.db)
        self.energy_history.restore_sessions()
        self.energy_history.merge(self.energy.days)
        imported=read_json(self.data_dir/'energy-history.json') or {}
        self.energy_history.merge(imported.get('days',{}))
        for archive in imported.get('archives',[]):
            if isinstance(archive,dict):self.energy_history.merge(archive.get('days',{}))
        # Resume from the recovered daily total, not from an older file counter.
        # Otherwise an archive's larger checkpoint would mask new consumption.
        self.energy.days=self.energy_history.days()
        self.energy.save()
        self.cache=dict(app_id=APP_ID,version=VERSION,channel=CHANNEL,updated=None,jobs=[],gpus=[],services=[],processes=[],host={})
        previous=self.store.session()
        if previous:
            self.cache.update(previous['snapshot'],app_id=APP_ID,version=VERSION,channel=CHANNEL,restored_session=previous['id'])
        self.session_id=self.store.begin_session(); self.last_session_save=None
        self.live_sample=None
        self.bridge_seq={}; self.bridge_current={}; self.conditions={}; self.alerted=set(); self.online={}
        self.last_history=0; self.last_processes=0; self.previous_active=None; self.imported={}; self.history_index={}; self.gpu_set=None
        self.activity={}; self.cancel_requests={}; self.cancel_lock=asyncio.Lock(); self.bionic_control_ready=False
        self.executors=Executors(self.data_dir);self.ai_controls=ai_processes.Controls(self.data_dir);self.bionic_revision=0;self.job_control=JobControls(self);self.force_tokens={};self.executor_busy=set();self.forced_ports={}
        self.work_sampler=WorkSampler()
        self.gpu_preferences=Preferences(self.data_dir);self.preference_lock=asyncio.Lock()
        for (raw,) in self.store.db.execute("SELECT data FROM jobs WHERE status IN ('running','starting','waiting')"):
            pending=json.loads(raw)
            if pending.get('cancel_requested_at') and pending.get('prompt_id') and str(pending.get('port','')).isdigit():
                port=int(pending['port'])
                if port in self.settings['ports']:
                    self.cancel_requests[pending['key']]=dict(at=pending['cancel_requested_at'],port=port,prompt_id=pending['prompt_id'])
        for action in reversed(self.store.actions()):
            if action['state'] in ('force_sending','restarting'):
                self.store.action(dict(key=action['key']),'unconfirmed','Монитор перезапущен во время операции. Проверьте состояние ComfyUI; команда автоматически не повторяется',action['id'])
                continue
            if action['state'] in ('sending','accepted','unknown') and action.get('prompt_id') and str(action.get('port','')).isdigit():
                port=int(action['port'])
                if port in self.settings['ports']:
                    self.cancel_requests[action['key']]=dict(at=action['requested'],port=port,prompt_id=action['prompt_id'],
                        action_id=action['id'],accepted=action['state']=='accepted')

    async def cancel_job(self,key):
        async with self.cancel_lock:
            row=next((j for j in self.cache.get('jobs',[]) if j.get('key')==key),None)
            if not row or row.get('status') not in ACTIVE:
                raise web.HTTPConflict(text='Задача уже завершена или отсутствует в текущей очереди')
            if self.cache.get('restored_session') or time.time()-(self.cache.get('updated') or 0)>max(10,self.settings['interval']*3):
                raise web.HTTPConflict(text='Нет свежих данных. Дождитесь восстановления связи')
            if key in self.cancel_requests:
                return dict(requested=True,message='Остановка уже запрошена. Ожидаем подтверждения ComfyUI.')
            action=self.store.action(row,message='Проверка и отправка адресной отмены')
            try:
                return await self.perform_cancel(row,action['id'])
            except web.HTTPException as error:
                self.store.action(row,'rejected',error.text,action['id'])
                raise
            except (OSError,ValueError,TimeoutError) as error:
                self.store.action(row,'rejected',str(error),action['id'])
                raise web.HTTPConflict(text=str(error))

    async def executor_preview(self,operation,key=None,port=None):
        if operation not in ('kill','restart'):raise ValueError('Неизвестная операция')
        if self.executor_busy:raise ValueError('Дождитесь завершения предыдущей операции ComfyUI')
        if self.cache.get('restored_session'):raise ValueError('Архив не позволяет управлять процессами')
        row=next((j for j in self.cache.get('jobs',[]) if j.get('key')==key),None) if key else None
        if key and (not row or row.get('status') not in ACTIVE):raise ValueError('Задача уже завершена или отсутствует')
        if operation=='kill' and not row and port is None:raise ValueError('Выберите задачу или сервис')
        port=int(row['port'] if row else port)
        if port not in self.settings['ports']:raise ValueError('Неизвестный сервис')
        if row and not row.get('prompt_id'):raise ValueError('Ожидающее задание CUDA FIFO отменяется без убийства процесса')
        spec=await asyncio.to_thread(self.executors.resolve,port,operation)
        affected=[dict(key=j['key'],job_id=j.get('job_id') or j.get('id'),model=j.get('model')) for j in self.cache.get('jobs',[])
            if str(j.get('port'))==str(port) and j.get('prompt_id') and j.get('status') in ACTIVE]
        self.force_tokens={k:v for k,v in self.force_tokens.items() if v['expires']>time.time()}
        token=secrets.token_urlsafe(32)
        self.force_tokens[token]=dict(spec=spec,operation=operation,key=key,expires=time.time()+45)
        return dict(token=token,operation=operation,port=port,pid=spec['pid'],affected=affected,
            warning='Будет принудительно завершён весь процесс ComfyUI и его дочерние процессы. Все задачи этого сервиса будут прерваны; несохранённые результаты и внутренняя очередь потеряются. Очередь CUDA FIFO на диске сохраняется. Диспетчер будет приостановлен на время операции.' if spec['pid'] else 'ComfyUI будет запущен сохранённой командой. Генерация заново не отправляется.')

    async def executor_execute(self,token):
        plan=self.force_tokens.pop(token,None)
        if not plan or plan['expires']<time.time():raise ValueError('Подтверждение истекло. Откройте его заново')
        if self.cache.get('restored_session'):raise ValueError('Управление из архива недоступно')
        spec=plan['spec'];port=spec['port']
        if port not in self.settings['ports'] or self.executor_busy:raise ValueError('Сервис уже изменяется или отключён в настройках')
        self.executor_busy.add(port)
        row=next((j for j in self.cache.get('jobs',[]) if j.get('key')==plan['key']),dict(key='service:'+str(port),port=str(port),job_id='ComfyUI :'+str(port)))
        if plan['key'] and (row['key']!=plan['key'] or row.get('status') not in ACTIVE or str(row.get('port'))!=str(port)):
            self.executor_busy.discard(port)
            raise web.HTTPConflict(text='Выбранная задача уже вышла из очереди. Процесс не завершён')
        action=self.store.action(row,'force_sending','Принудительная остановка процесса PID '+str(spec['pid']))
        dispatcher=DispatcherPause(self.settings['bionic_path'])
        killed=False
        try:
            await asyncio.to_thread(self.executors.recheck,spec)
            if spec['pid'] is not None:
                try:spec=dict(spec,environment=await asyncio.to_thread(psutil.Process(spec['pid']).environ))
                except psutil.AccessDenied:pass
            # If the server responds, refuse a stale task selection. A hung HTTP
            # endpoint must never prevent the explicitly confirmed process kill.
            if plan['key'] and not plan.get('submission_unknown'):
                async with ClientSession(timeout=ClientTimeout(total=.7),trust_env=False) as session:
                    queue=await self.fetch(session,port,'/queue')
                if isinstance(queue,dict) and all(isinstance(queue.get(k),list) for k in ('queue_running','queue_pending')):
                    if not any(len(j)>1 and j[1]==row.get('prompt_id') for j in queue['queue_running']+queue['queue_pending']):
                        raise ValueError('Выбранная задача уже вышла из очереди. Процесс не завершён')
            await asyncio.to_thread(dispatcher.pause)
            if plan.get('fifo_job_id'):
                current=await asyncio.to_thread(queue_jobs.read_record,self.settings['bionic_path'],plan['fifo_job_id'])
                if queue_jobs.record_stamp(current)!=plan['fifo_stamp']:raise ValueError('Задание CUDA FIFO изменилось. Процесс не остановлен')
            pids=await asyncio.to_thread(self.executors.kill,spec);killed=bool(pids)
            affected=[j for j in self.cache.get('jobs',[]) if str(j.get('port'))==str(port) and j.get('prompt_id') and j.get('status') in ACTIVE]
            await asyncio.to_thread(self.finish_executor_records,port)
            if plan.get('submission_unknown'):
                await asyncio.to_thread(queue_jobs.cancel_record,self.settings['bionic_path'],plan['fifo_job_id'],plan['fifo_stamp'])
            for job in affected:
                job.update(status='cancelled' if job['key']==plan['key'] else 'error',finished=time.time(),can_cancel=False,can_force=False,
                    error='Процесс ComfyUI принудительно завершён пользователем',cancel_requested_at=0,health=None)
                self.store.job(job);self.cancel_requests.pop(job['key'],None)
                for pending in self.store.actions(job['key']):
                    if pending['state'] in ('sending','accepted','unknown'):
                        self.store.action(job,'force_killed','Завершено принудительным убийством процесса',pending['id'])
            self.cache['jobs']=[j for j in self.cache.get('jobs',[]) if j not in affected]
            self.forced_ports[port]=time.time()
            for service in self.cache.get('services',[]):
                if service['port']==port:service.update(online=False,control_state='restarting' if plan['operation']=='restart' else 'killed')
            self.store.action(row,'force_killed','ОС подтвердила завершение PID: '+','.join(map(str,pids)),action['id'])
            if plan['operation']=='restart':
                self.store.action(row,'restarting','Запускается ComfyUI; генерация заново не отправляется',action['id'])
                new_pid=await asyncio.to_thread(self.executors.start,spec,self.data_dir)
                async with ClientSession(timeout=ClientTimeout(total=1),trust_env=False) as session:
                    ready=False;deadline=time.monotonic()+30
                    while time.monotonic()<deadline:
                        stats=await self.fetch(session,port,'/system_stats')
                        queue=await self.fetch(session,port,'/queue') if stats is not None else None
                        if isinstance(queue,dict) and all(isinstance(queue.get(k),list) for k in ('queue_running','queue_pending')):
                            current,_=await asyncio.to_thread(self.executors.discover,[port])
                            ready=current.get(port,{}).get('pid')==new_pid
                            if ready:break
                        if not psutil.pid_exists(new_pid):break
                        await asyncio.sleep(.5)
                if not ready:raise RuntimeError('Процесс запущен, но ComfyUI ещё не подтвердил готовность. Проверьте журнал comfy-restart-'+str(port)+'.log')
                self.store.action(row,'restarted','ComfyUI снова отвечает, PID '+str(new_pid),action['id'])
                for service in self.cache.get('services',[]):
                    if service['port']==port:service.update(online=True,control_state='restarted')
            if plan.get('clone_record'):
                queued=await asyncio.to_thread(queue_jobs.clone,self.settings['bionic_path'],plan['clone_record'],plan['new_job_id'])
                self.store.action(row,'restarted','Задание повторно поставлено в CUDA FIFO: '+queued['job_id'],action['id'])
            self.store.event('warning',('ComfyUI перезапущен' if plan['operation']=='restart' else 'Процесс ComfyUI убит')+' · :'+str(port),row['key'])
            if plan.get('clone_record'):return dict(message='ComfyUI перезапущен. Новая задача поставлена в конец CUDA FIFO: '+queued['job_id'],new_job_id=queued['job_id'],killed_pids=pids)
            return dict(message='ComfyUI перезапущен и отвечает.' if plan['operation']=='restart' else 'Процесс ComfyUI завершён. Зависшая задача больше не выполняется.',killed_pids=pids)
        except Exception as error:
            self.store.action(row,'restart_failed' if plan['operation']=='restart' else 'force_failed',str(error),action['id'])
            raise web.HTTPConflict(text=str(error))
        finally:
            try:
                await asyncio.to_thread(dispatcher.resume)
                if plan.get('clone_record') and 'queued' in locals():await asyncio.to_thread(queue_jobs.ensure_worker,self.settings['bionic_path'])
            except Exception:logging.exception('Dispatcher resume failed')
            self.executor_busy.discard(port)
            self.cache['actions']=self.store.actions()

    def finish_executor_records(self,port):
        # Worker is paused under its singleton lock; do not leave a running
        # upstream record that would be picked up again after server recovery.
        for record in RecordIndex().read(self.settings['bionic_path']):
            if record.get('upstream_id') and str(record.get('comfyui','')).rsplit(':',1)[-1]==str(port) and record.get('dispatch_status') in ACTIVE:
                path=job_path(self.settings['bionic_path'],record['job_id'])
                with job_lock(path):
                    current=read_json(path)
                    if current.get('upstream_id')==record['upstream_id']:
                        current.update(dispatch_status='cancelled',finished_at=time.time(),error='Принудительно завершён процесс ComfyUI')
                        write_json(path,current)

    async def perform_cancel(self,row,action_id):
        key=row['key']
        if key.startswith('bionic:') and not row.get('prompt_id'):
            record=await asyncio.to_thread(cancel_waiting,self.settings['bionic_path'],row.get('job_id'))
            row.update(self.record_job(record))
            if record.get('dispatch_status')=='cancelled':
                row.update(can_cancel=False,cancel_requested_at=record['cancel_requested_at'])
                self.store.job(row)
                self.store.action(row,'cancelled','Ожидающее задание отменено до передачи в ComfyUI',action_id)
                self.store.event('task','Отменено ожидающее задание CUDA FIFO: '+str(row.get('job_id')),key)
                self.cache['jobs']=[j for j in self.cache['jobs'] if j.get('key')!=key]
                return dict(requested=True,message='Задание отменено до передачи в ComfyUI.')
            # The dispatcher won the lock: follow only its freshly stored upstream ID.
            self.store.action(row,'sending','Задание уже передано; проверяем очередь ComfyUI',action_id)
        try: port=int(row.get('port',''))
        except (TypeError,ValueError): raise ValueError('У задачи нет адреса ComfyUI')
        pid=row.get('prompt_id')
        if port not in self.settings['ports'] or not isinstance(pid,str) or not pid or len(pid)>200:
            raise ValueError('Задача ещё не передана в ComfyUI. Отмена общей очереди пока недоступна')
        sent=False
        try:
            async with ClientSession(timeout=ClientTimeout(total=5),trust_env=False) as session:
                queue=await self.fetch(session,port,'/queue')
                if not isinstance(queue,dict) or not isinstance(queue.get('queue_running'),list) or not isinstance(queue.get('queue_pending'),list):
                    raise web.HTTPConflict(text='ComfyUI не отвечает. Остановка не отправлена')
                active=queue['queue_running']+queue['queue_pending']
                if not any(isinstance(item,(list,tuple)) and len(item)>1 and item[1]==pid for item in active):
                    raise web.HTTPConflict(text='Задачи уже нет в очереди ComfyUI. Обновите монитор')
                # This endpoint classifies the ID and cancels it atomically on the server.
                # Never fall back to a global interrupt, which could stop the next job.
                sent=True
                async with session.post(f'http://127.0.0.1:{port}/api/jobs/{quote(pid,safe="")}/cancel',json={}) as response:
                    if response.status in (404,405): raise web.HTTPConflict(text='Эта версия ComfyUI не поддерживает адресную отмену. Обновите ComfyUI')
                    if response.status!=200: raise web.HTTPBadGateway(text='ComfyUI отклонил запрос остановки')
                    result=await response.json()
                    if result.get('cancelled') is not True: raise web.HTTPConflict(text='ComfyUI не подтвердил отмену: задача могла уже завершиться')
        except (OSError,asyncio.TimeoutError,ValueError,ClientError):
            if not sent: raise web.HTTPBadGateway(text='ComfyUI недоступен. Остановка не отправлена')
            self.cancel_requests[key]=dict(at=time.time(),port=port,prompt_id=pid,action_id=action_id,accepted=False)
            row['cancel_requested_at']=self.cancel_requests[key]['at']; self.store.job(row)
            self.store.action(row,'unknown','Нет ответа после отправки. Повторная отправка заблокирована до проверки результата',action_id)
            return dict(requested=True,message='Запрос отправлен, ответ не получен. Проверяем результат; повтор не отправляем.')
        self.cancel_requests[key]=dict(at=time.time(),port=port,prompt_id=pid,action_id=action_id,accepted=True)
        row['cancel_requested_at']=self.cancel_requests[key]['at']
        self.store.job(row)
        self.store.action(row,'accepted','ComfyUI принял адресную отмену. Ожидаем итог задачи',action_id)
        self.store.event('warning','Запрошена остановка: '+row.get('model','ComfyUI'),key)
        return dict(requested=True,message='Остановка запрошена. Ожидаем выхода задачи из очереди.')


    def assess_activity(self,jobs,gpus,now):
        loads=[g.get('load') for g in gpus]
        idle=bool(loads) and all(isinstance(v,(int,float)) and v<5 for v in loads)
        active=set()
        for row in jobs:
            key=row['key']; active.add(key)
            waiting_bionic=row.get('key','').startswith('bionic:') and row['status']=='waiting' and not row.get('prompt_id')
            row['can_cancel']=bool(row.get('prompt_id') and str(row.get('port')) in {str(p) for p in self.settings['ports']}) or (waiting_bionic and self.bionic_control_ready)
            row['can_force']=bool(row.get('prompt_id') and str(row.get('port')) in {str(p) for p in self.settings['ports']}) or bool(self.bionic_revision>=2 and ((row.get('executor')=='local_3d' and row.get('process_pid') and row.get('live_confirmed')) or waiting_bionic or (row.get('key','').startswith('bionic:') and row['status']=='starting' and row.get('executor')!='local_3d' and str(row.get('port')) in {str(p) for p in self.settings['ports']})))
            row['can_restart_job']=self.bionic_revision>=2 and (row.get('key','').startswith('bionic:') or bool(row.get('prompt_id')))
            row['cancel_reason']='Диспетчер CUDA FIFO не поддерживает отмену или не отвечает' if waiting_bionic and not self.bionic_control_ready else ''
            if key in self.cancel_requests: row['cancel_requested_at']=self.cancel_requests[key]['at']
            row.update(health='waiting',health_reason='',no_progress_seconds=None)
            if row['status'] not in ('running','starting'): continue
            if row.get('live_confirmed') is False:
                self.activity.pop(key,None)
                row.update(health='unknown',health_reason='Не подтверждён процесс ИИ-задачи CUDA FIFO.' if row.get('executor')=='local_3d' else 'Задача не подтверждена текущей очередью ComfyUI. Проверьте связь с сервисом.')
                row['can_cancel']=False
                continue
            e=self.bridge_current.get((int(row['port']),row.get('prompt_id'))) if str(row.get('port','')).isdigit() else None
            data=e.get('data',{}) if e else {}
            fingerprint=tuple(row['local_activity']) if row.get('local_activity') else (e.get('type'),data.get('node'),data.get('value'),data.get('max')) if e else ('no-bridge',)
            tracker=self.activity.setdefault(key,dict(fingerprint=fingerprint,changed=now,idle_since=None,alerted=False))
            # Observation gaps never count as continuously observed inactivity.
            if now-tracker.get('seen',now)>max(30,self.settings['interval']*3):
                tracker.update(changed=now,idle_since=None)
            if fingerprint!=tracker['fingerprint']:
                tracker.update(fingerprint=fingerprint,changed=now,idle_since=None)
            tracker['seen']=now
            if idle:
                if tracker['idle_since'] is None: tracker['idle_since']=now
            else: tracker['idle_since']=None
            elapsed=max(0,now-tracker['changed']); threshold=self.settings['stall_seconds']
            stalled=elapsed>=threshold and tracker['idle_since'] is not None and now-tracker['idle_since']>=threshold
            row.update(health='suspected_hang' if stalled else 'unknown' if not e else 'no_progress' if elapsed>=threshold else 'active',
                       last_progress_at=e.get('ts') if e else None,current_node=e.get('current_node',data.get('node')) if e else None,
                       health_confidence='observed_progress' if e else 'queue_and_gpu_only',
                       no_progress_seconds=elapsed if e else None,
                       health_reason=('Нет изменений прогресса и все GPU простаивают. Возможно зависание; это оценка, а не подтверждённый сбой.' if stalled and e else
                                      'Задача числится выполняющейся, но все GPU долго простаивают. Возможно зависание или работа на CPU. Точные шаги недоступны; подключите GPU Monitor Bridge.' if stalled else
                                      'Точные шаги недоступны. Наблюдаем очередь и простой GPU; подключите GPU Monitor Bridge для контроля прогресса.' if not e else
                                      'Долго нет изменений прогресса. Возможен длительный узел или загрузка модели.' if elapsed>=threshold else 'Прогресс отслеживается.'))
            if stalled and not tracker['alerted']:
                self.store.event('warning','Возможно зависание: '+row.get('model','ComfyUI'),key); tracker['alerted']=True
            elif tracker['alerted'] and not stalled:
                self.store.event('recovery','Активность задачи восстановилась: '+row.get('model','ComfyUI'),key); tracker['alerted']=False
        self.activity={k:v for k,v in self.activity.items() if k in active}

    async def fetch(self,session,port,path):
        try:
            async with session.get(f'http://127.0.0.1:{port}{path}') as response:
                if response.status!=200: return None
                return await response.json(content_type=None)
        except (OSError,asyncio.TimeoutError,ValueError,ClientError): return None

    def save_payload(self,key,graph,extra=None):
        if not isinstance(graph,dict) or not graph:return
        payload=json.dumps(dict(workflow=graph))
        if len(payload)>10*1024*1024:return
        previous=self.store.db.execute('SELECT data FROM job_payloads WHERE key=?',(key,)).fetchone()
        if previous and previous[0]==payload:return
        self.store.db.execute('INSERT OR REPLACE INTO job_payloads VALUES(?,?)',(key,payload));self.store.db.commit()

    def record_job(self,r):
        graph=r.get('workflow',{}); model,prefix,caption=describe(graph)
        port=str(r.get('comfyui','')).rsplit(':',1)[-1]
        row=dict(key='bionic:'+str(r['job_id']),id=r['job_id'],job_id=r['job_id'],prompt_id=r.get('upstream_id'),model=r.get('model_key',model),
          prefix=prefix,caption=caption,port=port,source=str(r.get('submitted_by') or r.get('requester') or r.get('source') or 'Не записан'),
          created=r.get('created_at'),started=r.get('started_at'),finished=r.get('finished_at'),status=r['dispatch_status'],
          signature=signature(graph) if graph else signature({'local':{'class_type':str(r.get('executor'))+':'+str(r.get('model_key')),'inputs':r.get('generation_options') or {}}}),observed=False,error=str(r.get('error') or '')[:2000],executor=r.get('executor','comfyui'),restarted_from=r.get('restarted_from'),queue_name='CUDA FIFO',process_pid=r.get('process_pid'))
        old=self.store.db.execute('SELECT data FROM jobs WHERE key=?',(row['key'],)).fetchone()
        old=json.loads(old[0]) if old else {}
        if old.get('cancel_requested_at') and old.get('status')=='cancelled' and row['status'] in ACTIVE|{'error'}:
            row.update(status='cancelled',finished=old.get('finished'),error='')
        return row

    def history_job(self,port,pid,entry,lookup):
        prompt=entry.get('prompt',[]); graph=prompt[2] if len(prompt)>2 and isinstance(prompt[2],dict) else {}
        extra=prompt[3] if len(prompt)>3 and isinstance(prompt[3],dict) else {}; r=lookup.get((str(port),pid))
        row=self.record_job(r) if r else dict(key=f'{port}:{pid}',id=pid,prompt_id=pid,port=str(port),source=str(extra.get('client_id') or 'Не записан'),created=None,observed=False,signature=signature(graph))
        self.save_payload(row['key'],graph,extra)
        model,prefix,caption=describe(graph); row.update(job_id=row.get('job_id') or row.get('id'),model=row.get('model',model),prefix=prefix,caption=caption,outputs=[])
        status=entry.get('status',{}); messages=status.get('messages',[])
        for kind,data in messages:
            t=numeric(data.get('timestamp')); t=t/1000 if t and t>1e11 else t
            if kind=='execution_start': row['started']=t
            if kind in ('execution_success','execution_error','execution_interrupted'): row['finished']=t
            if kind=='execution_error': row['error']=str(data.get('exception_message','Ошибка выполнения'))[:2000]
        if status.get('completed') or status.get('status_str')=='error':
            row['status']='error' if status.get('status_str')=='error' else 'completed'
            if any(kind=='execution_interrupted' for kind,_ in messages): row['status']='cancelled'
        else: row['status']='running'
        for output in entry.get('outputs',{}).values():
            for kind in ('images','gifs','audio','videos'):
                for asset in output.get(kind,[]):
                    if isinstance(asset,dict) and isinstance(asset.get('filename'),str): row['outputs'].append(dict(filename=asset['filename'],subfolder=asset.get('subfolder',''),type=asset.get('type','output'),kind=kind))
        if row.get('finished') and row.get('started'):
            row['duration_seconds']=max(0,row['finished']-row['started'])
            old=self.store.db.execute('SELECT data FROM jobs WHERE key=?',(row['key'],)).fetchone(); old=json.loads(old[0]) if old else {}
            row['energy']=old.get('energy') or self.store.interval_energy(row['started'],row['finished'])
        return row

    async def snapshot(self,session):
        now=time.time(); ports=self.settings['ports']
        if ports and (not hasattr(self,'last_executor_scan') or now-self.last_executor_scan>=10):
            try:await asyncio.to_thread(self.executors.discover,ports)
            except (psutil.Error,OSError):logging.exception('Executor discovery failed')
            self.last_executor_scan=now
        fifo=self.settings['bionic_path']
        self.bionic_control_ready=bool(fifo) and await asyncio.to_thread(bionic_available,fifo)
        self.bionic_revision=(read_json(Path(fifo)/'monitor-control.json') or {}).get('revision',0) if fifo else 0
        try:
            if fifo and 'CONTROL_REVISION = 2' in (Path(self.settings['bionic_path'])/'queue_worker.py').read_text(encoding='utf-8') and (Path(self.settings['bionic_path'])/'fifo_process.py').is_file():self.bionic_revision=2
        except OSError:pass
        records=await asyncio.to_thread(self.index.read,self.settings['bionic_path']); lookup={}
        imported={}
        for i,r in enumerate(records):
            if i and i%16==0:await asyncio.sleep(0)
            if r.get('upstream_id'): lookup[(str(r.get('comfyui','')).rsplit(':',1)[-1],r['upstream_id'])]=r
            stamp=fingerprint(r)
            if self.imported.get(r.get('job_id'))!=stamp:
                self.store.job(self.record_job(r),notify=True)
            imported[r.get('job_id')]=stamp
        self.imported=imported
        records_by_key={'bionic:'+str(r.get('job_id')):r for r in records}
        for action in self.store.actions():
            if action['state'] not in ('sending','accepted','unknown'): continue
            record=records_by_key.get(action['key'])
            if record and record.get('dispatch_status') in ('completed','error','cancelled') and not record.get('upstream_id'):
                self.store.action(self.record_job(record),record['dispatch_status'],'Подтверждено записью диспетчера',action['id'])
        live=await asyncio.gather(*(self.fetch(session,p,'/queue') for p in ports))
        jobs=[]; seen=set(); services=[]
        for port,q in zip(ports,live):
            online=isinstance(q,dict) and isinstance(q.get('queue_running'),list); previous=self.online.get(port)
            if previous is not None and online!=previous: self.store.event('service',f'ComfyUI · {port}: '+('связь восстановлена' if online else 'нет связи'))
            self.online[port]=online; services.append(dict(port=port,online=online,checked=now,progress_source='history'))
            if not online: continue
            bridge=await self.fetch(session,port,'/gpu-monitor/events?after='+str(self.bridge_seq.get(port,0)))
            if isinstance(bridge,dict) and isinstance(bridge.get('events'),list):
                services[-1]['progress_source']='bridge'
                if bridge.get('last',0)<self.bridge_seq.get(port,0):
                    self.bridge_seq[port]=0
                    self.bridge_current={k:v for k,v in self.bridge_current.items() if k[0]!=port}
                for e in bridge['events']:
                    self.bridge_seq[port]=max(self.bridge_seq.get(port,0),e.get('seq',0)); data=e.get('data',{}); pid=data.get('prompt_id')
                    if pid:
                        previous_event=self.bridge_current.get((port,pid),{})
                        e['current_node']=data.get('node',previous_event.get('current_node'))
                        if e.get('type')=='execution_start': e['started']=e.get('ts')
                        elif previous_event.get('started'): e['started']=previous_event['started']
                        self.bridge_current[(port,pid)]=e
            for state,key in [('running','queue_running'),('waiting','queue_pending')]:
                for item in q.get(key,[]):
                    if not isinstance(item,list) or len(item)<4 or not isinstance(item[2],dict): continue
                    pid=item[1]; r=lookup.get((str(port),pid)); graph=item[2]; extra=item[3] if isinstance(item[3],dict) else {}
                    model,prefix,caption=describe(graph)
                    row=self.record_job(r) if r else dict(key=f'{port}:{pid}',id=pid,prompt_id=pid,port=str(port),model=model,source=str(extra.get('client_id') or 'Не записан'),created=numeric(extra.get('create_time')),prefix=prefix,caption=caption,signature=signature(graph))
                    if row.get('created') and row['created']>1e11: row['created']/=1000
                    self.save_payload(row['key'],graph,extra)
                    row.update(executor='comfyui',status=state,progress=None,live_confirmed=True,phase='В очереди' if state=='waiting' else 'Выполнение · шаги недоступны')
                    if state=='running' and not row.get('started'):
                        self.first_seen.setdefault(row['key'],now)
                        old=self.store.db.execute('SELECT data FROM jobs WHERE key=?',(row['key'],)).fetchone(); old=json.loads(old[0]) if old else {}
                        row['started']=old.get('started') or self.first_seen[row['key']]; row['observed']=old.get('observed',True)
                    e=self.bridge_current.get((port,pid))
                    if e:
                        if e.get('started'): row['started']=e['started']; row['observed']=False
                        data=e['data']; typ=e.get('type')
                        if typ=='progress' and numeric(data.get('max')) and numeric(data.get('value')) is not None:
                            row['progress']=dict(step=data['value'],steps=data['max'],percent=min(100,100*data['value']/data['max'])); row['phase']='Шаги текущего узла'
                        elif typ=='executing': row['phase']='Узел '+str(data.get('node') or 'завершён')
                    row['eta']=self.store.prediction(row,now)
                    if row['eta']: row['forecast']=dict(at=now,finish=now+row['eta']['median_seconds'],samples=row['eta']['samples'])
                    row=self.store.job(row); jobs.append(row); seen.add(row['key'])
        for r in records:
            if r.get('dispatch_status') not in ACTIVE:continue
            row=self.record_job(r)
            if row['key'] not in seen and row['status'] in ACTIVE:
                row.update(phase='Очередь CUDA FIFO',progress=None,eta=None,live_confirmed=False)
                if r.get('executor')=='local_3d' and r['dispatch_status']=='running':
                    try:
                        spec=await asyncio.to_thread(queue_jobs.local_process,r)
                        row.update(live_confirmed=True,process_pid=spec['pid'],process_created=spec['created'],phase='3D · PID '+str(spec['pid']))
                        try:
                            cpu=psutil.Process(spec['pid']).cpu_times();log=Path(r.get('process_log') or (Path(r['output_dir'])/'run.log'));stamp=log.stat() if log.exists() else None
                            row['local_activity']=[cpu.user+cpu.system,stamp.st_size if stamp else None,stamp.st_mtime_ns if stamp else None]
                        except (psutil.Error,OSError):pass
                    except (psutil.Error,ValueError,OSError) as error:row['health_reason']=str(error)
                jobs.append(row)
        # Keep directly submitted tasks accessible when a hung HTTP server can
        # no longer return /queue. Force control still verifies the OS listener.
        for previous in self.cache.get('jobs',[]):
            if previous.get('status') in ACTIVE and previous.get('prompt_id') and not any(j['key']==previous['key'] for j in jobs):
                port=int(previous['port']) if str(previous.get('port','')).isdigit() else None
                if port in ports and not self.online.get(port):
                    jobs.append(dict(previous,live_confirmed=False,phase='ComfyUI не отвечает'))
        jobs.sort(key=lambda j:(0 if j['status'] in ('running','starting') else 1,j.get('created') or now))
        if now-self.last_history>=10:
            histories=await asyncio.gather(*(self.fetch(session,p,'/history?max_items=1000') if s['online'] else asyncio.sleep(0,result=None) for p,s in zip(ports,services)))
            current_history={}
            for port,history in zip(ports,histories):
                if isinstance(history,dict):
                    for i,(pid,entry) in enumerate(history.items()):
                        if i and i%16==0:await asyncio.sleep(0)
                        if not isinstance(entry,dict): continue
                        digest=fingerprint(entry)
                        cached=self.history_index.get((port,pid))
                        current_history[(port,pid)]=(digest,cached[1] if cached and cached[0]==digest else now)
                        if cached and cached[0]==digest and now-cached[1]>35: continue
                        self.store.job(self.history_job(port,pid,entry,lookup),notify=True)
            self.history_index=current_history
            self.last_history=now
        (gpus,gpu_error),host=await asyncio.gather(asyncio.to_thread(gpu_stats),asyncio.to_thread(host_stats,self.settings['output_path'] or str(self.data_dir)))
        sample_at=time.time()
        sample_clock=time.monotonic()
        self.assess_activity(jobs,gpus,sample_at)
        # Confirm cancellation only after a successful queue read; an offline service
        # is not evidence that the task has stopped.
        for key,request in list(self.cancel_requests.items()):
            port=request['port']; q=live[ports.index(port)] if port in ports else None
            if not isinstance(q,dict) or not all(isinstance(q.get(k),list) for k in ('queue_running','queue_pending')): continue
            if any(len(item)>1 and item[1]==request['prompt_id'] for item in q['queue_running']+q['queue_pending']): continue
            stored=self.store.db.execute('SELECT data FROM jobs WHERE key=?',(key,)).fetchone()
            saved=json.loads(stored[0]) if stored else {}
            history=await self.fetch(session,port,'/history/'+quote(request['prompt_id'],safe=''))
            if isinstance(history,dict) and isinstance(history.get(request['prompt_id']),dict):
                saved=self.history_job(port,request['prompt_id'],history[request['prompt_id']],lookup)
                self.store.job(saved)
            # A timeout after sending is ambiguous: absence alone is not proof of cancellation.
            if saved.get('status') not in ('completed','error','cancelled') and not request.get('accepted',True):
                if request.get('action_id'):
                    self.store.action(saved or dict(key=key),'unconfirmed','Задачи нет в очереди; результат остановки не подтверждён',request['action_id'])
                del self.cancel_requests[key]
                continue
            if saved.get('status') not in ('completed','error','cancelled'):
                saved.update(key=key,status='cancelled',finished=sample_at,cancel_requested_at=request['at'],health=None,health_reason='',can_cancel=False)
                self.store.job(saved)
            if request.get('action_id'):
                self.store.action(saved,saved['status'],'Подтверждено по истории или принятой отмене и выходу из очереди',request['action_id'])
            self.store.event('task','Задача вышла из очереди после запроса остановки',key)
            jobs[:]=[j for j in jobs if j['key']!=key]
            del self.cancel_requests[key]
        for g in gpus:
            uid=g['uuid']; power=g.get('power')
            if power is not None: self.peaks[uid]=max(self.peaks.get(uid,power),power)
            g['peak_power']=self.peaks.get(uid)
            if uid not in self.gpu_energy: self.gpu_energy[uid]=EnergyMeter(self.data_dir/('energy-'+uid+'.json'))
            g['energy']=self.gpu_energy[uid].sample(sample_at,power); g['sampled_at']=sample_at
        current_set={g['uuid'] for g in gpus}
        if self.gpu_set is not None and current_set!=self.gpu_set: self.energy.previous=None
        self.gpu_set=current_set
        for uid,meter in self.gpu_energy.items():
            if uid not in current_set: meter.sample(sample_at,None)
        powers=[g.get('power') for g in gpus]
        energy=self.energy.sample(sample_at,sum(powers) if powers and all(p is not None for p in powers) else None)
        self.store.sample(sample_at,[dict(g,cpu=host['cpu'],ram_percent=host['ram_percent']) for g in gpus])
        if now-self.last_processes>=10:
            self.cache['processes']=await asyncio.to_thread(process_stats)
            ai=await asyncio.to_thread(ai_processes.scan,self.cache['processes'],self.cache.get('process_memory'))
            for process in ai:
                bound=next((j for j in jobs if j.get('process_pid')==process['pid'] and j.get('process_created')==process['created']),None)
                process['job_key']=bound['key'] if bound else None
                process['port']=next((int(p) for p,spec in self.executors.profiles.items() if int(p) in ports and spec.get('pid')==process['pid'] and spec.get('created')==process['created']),None)
            self.cache['ai_executors']=ai;self.last_processes=now
        active_keys={j['key'] for j in jobs}
        self.first_seen={k:v for k,v in self.first_seen.items() if k in active_keys}
        if self.previous_active and not active_keys: self.store.event('queue','Очередь свободна')
        self.previous_active=active_keys; self.check_thresholds(gpus,sample_at)
        jobs[:]=[j for j in jobs if j.get('status') in ACTIVE and self.forced_ports.get(int(j['port']) if str(j.get('port','')).isdigit() else 0,0)<=now]
        for service in services:
            if self.forced_ports.get(service['port'],0)>now:service.update(online=False,control_state='restarting' if service['port'] in self.executor_busy else 'killed')
        self.cache.update(app_id=APP_ID,version=VERSION,updated=sample_at,gpus=gpus,jobs=jobs,services=services,energy=energy,host=host,gpu_error=gpu_error,error=None,
          bionic_control_ready=self.bionic_control_ready,cuda_fifo_revision=self.bionic_revision,actions=self.store.actions(),
          recent=self.store.jobs(status='completed',limit=5)['items'],events=self.store.events(),queue_eta=None,
          queue_eta_note='Общая FIFO и отдельные ComfyUI имеют разные расписания; время всей очереди не оценивается.')
        self.live_sample=sample_clock
        self.cache.pop('restored_session',None)
        self.checkpoint()
        if len(self.bridge_current)>4000: self.bridge_current={k:v for k,v in self.bridge_current.items() if any(str(k[0])==str(j['port']) and k[1]==j.get('prompt_id') for j in jobs)}

    def check_thresholds(self,gpus,now):
        active=set()
        for g in gpus:
            memory=100*g['memory_used']/g['memory_total'] if g.get('memory_used') is not None and g.get('memory_total') else None
            for metric,val,threshold,label in [('temperature',g.get('temperature'),self.settings['temperature_threshold'],'Температура'),('vram',memory,self.settings['vram_threshold'],'Видеопамять')]:
                key=g['uuid']+':'+metric; active.add(key)
                if val is not None and val>=threshold:
                    self.conditions.setdefault(key,now)
                    if now-self.conditions[key]>=self.settings['alert_duration'] and key not in self.alerted:
                        self.store.event('warning',f"{g['name']}: {label} {val:.0f}"+(' °C' if metric=='temperature' else ' %'),key); self.alerted.add(key)
                else:
                    self.conditions.pop(key,None)
                    if key in self.alerted: self.store.event('recovery',g['name']+': '+label.lower()+' в норме',key); self.alerted.remove(key)
        for key in set(self.conditions)-active: self.conditions.pop(key,None)

    async def memory_loop(self):
        while True:
            try: self.cache['process_memory']=await asyncio.to_thread(process_memory_stats)
            except Exception: logging.exception('Process memory collection failed')
            await asyncio.sleep(10)

    async def work_loop(self):
        while True:
            try:self.cache['windows_work']=await asyncio.to_thread(self.work_sampler.sample)
            except Exception:logging.exception('Windows process sampling failed')
            await asyncio.sleep(5)

    async def loop(self,app):
        memory_task=asyncio.create_task(self.memory_loop())
        work_task=asyncio.create_task(self.work_loop())
        try: await self.poll_loop(app)
        finally:
            memory_task.cancel()
            work_task.cancel()
            with contextlib.suppress(asyncio.CancelledError): await memory_task
            with contextlib.suppress(asyncio.CancelledError): await work_task

    async def poll_loop(self,app):
        async with ClientSession(timeout=ClientTimeout(total=2),trust_env=False) as session:
            while True:
                started=time.monotonic()
                try:
                    await self.snapshot(session)
                    await self.store.maintain(time.time())
                except Exception:
                    logging.exception('Snapshot failed'); self.cache['error']='Ошибка сбора данных. Подробности в диагностическом журнале.'
                await asyncio.sleep(max(.1,self.settings['interval']-(time.monotonic()-started)))

    def checkpoint(self, ended=False):
        now=time.monotonic()
        if ended or self.last_session_save is None or now-self.last_session_save>=60:
            self.energy_history.merge(self.energy.days,self.cache.get('updated'))
            self.store.save_session(self.session_id,self.cache,ended)
            self.last_session_save=now

    def close(self):
        self.checkpoint(ended=True)
        self.energy.save()
        for meter in self.gpu_energy.values(): meter.save()
        self.store.close()

def make_app(monitor,stop_event=None):
    @web.middleware
    async def local_only(request,handler):
        if request.host.split(':')[0] not in ('127.0.0.1','localhost'): raise web.HTTPForbidden()
        if request.method not in ('GET','HEAD'):
            origin=request.headers.get('Origin')
            if request.headers.get('X-GPU-Monitor')!='1' or (origin and origin!=request.scheme+'://'+request.host): raise web.HTTPForbidden(text='Операция доступна только из локального приложения')
        try: response=await handler(request)
        except (ValueError,TypeError,KeyError) as e: return web.json_response({'error':str(e)},status=400)
        except web.HTTPException as e:
            if request.path.startswith('/api/'): return web.json_response({'error':e.text},status=e.status)
            raise
        response.headers.update({'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Content-Security-Policy':"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"})
        return response
    app=web.Application(middlewares=[local_only],client_max_size=65536)
    async def index(r): return web.Response(text=(ROOT/'app.html').read_text(encoding='utf-8').replace('@APP_VERSION@',VERSION+('-'+CHANNEL if CHANNEL else '')),content_type='text/html')
    data_path=str(monitor.data_dir.resolve())
    async def status(r):
        age=time.monotonic()-monitor.live_sample if monitor.live_sample is not None else None
        return web.json_response(dict(monitor.cache,data_dir=data_path,sample_age_seconds=age))
    async def sessions(r):
        return web.json_response(dict(items=monitor.store.sessions(),current=monitor.session_id))
    async def session(r):
        result=monitor.store.session(r.match_info['id'])
        if result is None: raise web.HTTPNotFound()
        return web.json_response(result)
    async def cancel_job(r):
        body=await r.json()
        if not isinstance(body,dict) or not isinstance(body.get('key'),str): raise ValueError('Укажите задачу')
        return web.json_response(await monitor.cancel_job(body['key']))
    async def executor_preview(r):
        body=await r.json()
        if not isinstance(body,dict):raise ValueError('Неверный запрос')
        return web.json_response(await monitor.executor_preview(body.get('operation'),body.get('key'),body.get('port')))
    async def executor_execute(r):
        body=await r.json()
        if not isinstance(body,dict) or not isinstance(body.get('token'),str):raise ValueError('Требуется подтверждение операции')
        return web.json_response(await monitor.executor_execute(body['token']))
    async def job_preview(r):
        body=await r.json()
        return web.json_response(await monitor.job_control.preview(body['operation'],body['key']))
    async def job_execute(r):
        body=await r.json()
        return web.json_response(await monitor.job_control.execute(body['token'],body.get('route','job')))
    async def ai_preview(r):
        if monitor.cache.get('restored_session') or monitor.executor_busy:raise ValueError('Управление сейчас недоступно')
        body=await r.json();pid=int(body['pid']);created=float(body['created'])
        if any(j.get('process_pid')==pid for j in monitor.cache.get('jobs',[])):raise ValueError('Используйте управление заданием CUDA FIFO')
        return web.json_response(await asyncio.to_thread(monitor.ai_controls.preview,body['operation'],pid,created,monitor.cache.get('processes',[]),monitor.cache.get('process_memory')))
    async def ai_execute(r):
        if monitor.cache.get('restored_session') or monitor.executor_busy:raise ValueError('Управление сейчас недоступно')
        body=await r.json();monitor.executor_busy.add('ai')
        saved=monitor.ai_controls.tokens.get(body['token'],{}).get('spec',{})
        row=dict(key='ai:'+str(saved.get('pid'))+':'+str(saved.get('created')),job_id='PID '+str(saved.get('pid')),model=Path(saved.get('exe','ИИ-исполнитель')).name)
        action=monitor.store.action(row,'force_sending','Ручное действие с ИИ-исполнителем')
        try:
            result=await asyncio.to_thread(monitor.ai_controls.execute,body['token'])
            monitor.store.action(row,'restarted' if result['new_pid'] else 'force_killed',result['message'],action['id']);return web.json_response(result)
        except Exception as error:
            monitor.store.action(row,'force_failed',str(error),action['id']);raise ValueError(str(error))
        finally:monitor.executor_busy.discard('ai');monitor.cache['actions']=monitor.store.actions()
    async def desktop_info(r):
        return web.json_response(await asyncio.to_thread(desktop_gpu.inspect))
    async def gpu_apps(r):
        topology=await asyncio.to_thread(desktop_gpu.inspect)
        memory=monitor.cache.get('process_memory') or {}
        rows=await asyncio.to_thread(candidates,memory,topology['adapters'])
        return web.json_response(dict(items=await asyncio.to_thread(monitor.gpu_preferences.describe,rows),measured_at=memory.get('updated')))
    async def gpu_preference(r):
        if monitor.cache.get('restored_session'):raise ValueError('Дождитесь актуальных данных перед настройкой GPU')
        body=await r.json()
        if not isinstance(body,dict) or body.get('operation') not in ('apply','restore','discrete','batch'):raise ValueError('Неизвестная операция')
        async with monitor.preference_lock:
            old_mode=monitor.settings['monitor_gpu']
            if body['operation']=='batch':
                info=await asyncio.to_thread(desktop_gpu.inspect)
                mode=body.get('monitor_gpu',old_mode)
                monitor.gpu_preferences.check_gpu(mode,info)
                validate_settings(dict(monitor_gpu=mode),monitor.settings)
                result=await asyncio.to_thread(monitor.gpu_preferences.batch,body.get('apps',[]),info)
            elif body['operation']=='restore':
                result=await asyncio.to_thread(monitor.gpu_preferences.restore)
                mode='system'
            else:
                info=await asyncio.to_thread(desktop_gpu.inspect)
                high=body['operation']=='discrete'
                result=await asyncio.to_thread(monitor.gpu_preferences.apply,body.get('apps',[]),info,high)
                mode='high_performance' if high else 'power_saving'
            new=validate_settings(dict(monitor_gpu=mode),monitor.settings)
            atomic_json(monitor.data_dir/'settings.json',new);monitor.settings=new
            monitor.store.event('settings','Предпочтение GPU обычных приложений: '+mode)
            result['monitor_window_restart_required']=mode!=old_mode
            return web.json_response(result)
    async def overlay_info(r):
        return web.json_response(dict(processes=await asyncio.to_thread(nvidia_overlay.scan)))
    async def overlay_close(r):
        result=await asyncio.to_thread(nvidia_overlay.close)
        monitor.store.event('settings',result['message'])
        return web.json_response(result)
    async def windows_info(r):return web.json_response(monitor.cache.get('windows_work') or dict(processes=[],rates={},volumes=[]))
    async def windows_app(r):
        return web.json_response(dict(path=await asyncio.to_thread(app_path,int(r.query['pid']),float(r.query['created']))))
    async def settings(r):
        if r.method=='POST':
            if monitor.executor_busy:raise ValueError('Дождитесь завершения управления ComfyUI перед изменением настроек')
            new=validate_settings(await r.json(),monitor.settings)
            atomic_json(monitor.data_dir/'settings.json',new)
            if any(new[k]!=monitor.settings[k] for k in ('ports','bionic_path')):
                monitor.force_tokens.clear()
                monitor.job_control.tokens.clear()
                monitor.ai_controls.tokens.clear()
            if new['ports']!=monitor.settings['ports']:
                monitor.last_history=0
                monitor.last_executor_scan=0
            monitor.settings=new
        elif r.method!='GET': raise web.HTTPMethodNotAllowed(r.method,['GET','POST'])
        return web.json_response(dict(monitor.settings,version=VERSION) if r.method=='GET' else monitor.settings)
    def bounds(r):
        end=float(r.query.get('end',time.time())); start=float(r.query.get('start',end-3600))
        if not math.isfinite(start) or not math.isfinite(end) or end<start or end-start>91*86400: raise ValueError('Допустим период до 90 дней')
        return start,end
    async def history(r):
        start,end=bounds(r)
        points=await monitor.store.offload(Store.points,start,end,r.query.get('gpu'))
        return web.json_response(dict(start=start,end=end,points=points))
    async def jobs(r):
        end=float(r.query.get('end',time.time()+1)); start=float(r.query.get('start',0)); limit=max(1,min(500,int(r.query.get('limit',100)))); offset=max(0,int(r.query.get('offset',0)))
        return web.json_response(await monitor.store.offload(Store.jobs,r.query.get('q','')[:200],r.query.get('status',''),r.query.get('port',''),start,end,limit,offset))
    async def actions(r):
        return web.json_response(dict(items=monitor.store.actions(r.query.get('key'))))
    async def energy(r):
        monitor.energy_history.merge(monitor.energy.days,monitor.cache.get('updated'))
        monthly=monitor.energy_history.month(r.query.get('month'),monitor.settings['tariff'],monitor.settings['currency'])
        return web.json_response(dict(days=monitor.energy_history.days(),month=monthly,gpus={uid:m.days for uid,m in monitor.gpu_energy.items()},scope='all_gpus',timezone='Europe/Moscow'))
    async def export(r):
        if r.query.get('type')=='jobs':
            result=await monitor.store.offload(Store.jobs,search=r.query.get('q',''),status=r.query.get('status',''),port=r.query.get('port',''),start=float(r.query.get('start',0)),end=float(r.query.get('end',time.time()+1)),limit=100000)
            rows=result['items']; fields=['job_id','prompt_id','id','model','source','port','status','created','started','finished','duration_seconds','error']
        else:
            start,end=bounds(r); rows=await monitor.store.offload(Store.points,start,end,r.query.get('gpu'),limit=50000); fields=['ts','uuid','name','load','memory_used','memory_total','temperature','power','cpu','ram_percent']
        return web.Response(text=await asyncio.to_thread(csv_text,rows,fields),content_type='text/csv',charset='utf-8',headers={'Content-Disposition':'attachment; filename="gpu-monitor.csv"'})
    async def diagnostic(r):
        report=dict(version=VERSION,python=sys.version.split()[0],timestamp=time.time(),channel=CHANNEL,services=[{k:s.get(k) for k in ('online','progress_source')} for s in monitor.cache.get('services',[])],gpu_error=bool(monitor.cache.get('gpu_error')),gpus=[{k:g.get(k) for k in ('name','load','temperature','power')} for g in monitor.cache.get('gpus',[])],database_bytes=(monitor.data_dir/'monitor.sqlite3').stat().st_size)
        return web.json_response(report,headers={'Content-Disposition':'attachment; filename="gpu-monitor-diagnostic.json"'})
    def build_backup(store,documents):
        payload=io.BytesIO()
        with zipfile.ZipFile(payload,'w',zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('monitor.sqlite3',store.backup_bytes())
            for name,content in documents.items(): archive.writestr(name,content)
        return payload.getvalue()
    backup_lock=asyncio.Lock()
    async def backup(r):
        async with backup_lock:
            documents={'settings.json':json.dumps(monitor.settings,ensure_ascii=False,indent=2),
                       'daily-energy.json':json.dumps({'days':monitor.energy.days})}
            for uid,meter in monitor.gpu_energy.items():
                documents['energy-'+uid+'.json']=json.dumps({'days':meter.days})
            payload=await monitor.store.offload(build_backup,documents)
        return web.Response(body=payload,content_type='application/zip',headers={'Content-Disposition':'attachment; filename="gpu-monitor-backup.zip"'})
    async def asset(r):
        port=int(r.query['port'])
        if port not in monitor.settings['ports']: raise ValueError('Неизвестный сервис')
        params={key:r.query.get(key,'') for key in ('filename','subfolder','type')}
        if params['type'] not in ('output','temp','input') or any('..' in v or v.startswith(('/','\\')) or ':' in v for v in params.values()): raise ValueError('Неверный путь')
        async with ClientSession(timeout=ClientTimeout(total=10)) as session:
            async with session.get(f'http://127.0.0.1:{port}/view',params=params) as upstream:
                if upstream.status!=200: raise web.HTTPNotFound()
                mime=upstream.headers.get('Content-Type','').split(';')[0]
                if mime not in ('image/png','image/jpeg','image/webp','image/gif','audio/wav','audio/mpeg','video/mp4','video/webm'): raise web.HTTPUnsupportedMediaType()
                chunks=[]; size=0
                async for chunk in upstream.content.iter_chunked(65536):
                    size+=len(chunk)
                    if size>32*1024*1024: raise web.HTTPRequestEntityTooLarge(max_size=32*1024*1024,actual_size=size)
                    chunks.append(chunk)
                return web.Response(body=b''.join(chunks),content_type=mime)
    async def shutdown(r):
        if stop_event: stop_event.set()
        return web.json_response({'stopping':True})
    async def js(r): return web.FileResponse(ROOT/'assets'/'app.js')
    async def css(r): return web.FileResponse(ROOT/'assets'/'app.css')
    app.router.add_get('/',index); app.router.add_get('/app.js',js); app.router.add_get('/app.css',css)
    app.router.add_get('/api/sessions',sessions); app.router.add_get('/api/sessions/{id}',session)
    app.router.add_post('/api/jobs/cancel',cancel_job)
    app.router.add_post('/api/jobs/preview',job_preview);app.router.add_post('/api/jobs/execute',job_execute)
    app.router.add_post('/api/executors/preview',executor_preview);app.router.add_post('/api/executors/execute',executor_execute)
    app.router.add_post('/api/ai-executors/preview',ai_preview);app.router.add_post('/api/ai-executors/execute',ai_execute)
    app.router.add_get('/api/desktop-gpu',desktop_info)
    app.router.add_get('/api/gpu-apps',gpu_apps);app.router.add_post('/api/gpu-preference',gpu_preference)
    app.router.add_get('/api/nvidia-overlay',overlay_info);app.router.add_post('/api/nvidia-overlay/close',overlay_close)
    app.router.add_get('/api/windows-work',windows_info);app.router.add_get('/api/windows-app',windows_app)
    for path,handler in [('status',status),('history',history),('jobs',jobs),('actions',actions),('energy',energy),('export',export),('diagnostic',diagnostic),('asset',asset),('backup',backup)]: app.router.add_get('/api/'+path,handler)
    app.router.add_route('*','/api/settings',settings); app.router.add_post('/api/shutdown',shutdown)
    async def lifecycle(app):
        task=asyncio.create_task(monitor.loop(app)); yield; task.cancel()
        with contextlib.suppress(asyncio.CancelledError): await task
        monitor.close()
    app.cleanup_ctx.append(lifecycle); return app

async def main(args):
    import socket
    data=Path(args.data_dir) if args.data_dir else default_data_dir()
    if data.resolve()==default_data_dir().resolve():
        migrate_legacy(Path(os.environ.get('LOCALAPPDATA',str(ROOT)))/'AI GPU Monitor'/'Data',data)
    data.mkdir(parents=True,exist_ok=True)
    sock=socket.socket()
    if os.name=='nt': sock.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
    try: sock.bind(('127.0.0.1',args.port)); sock.listen(128); sock.setblocking(False)
    except OSError: sock.close(); print('Порт уже занят. Подключитесь к существующему GPU Monitor.',flush=True); return
    lock_path=data/'collector.lock'
    lock=lock_path.open('r+b' if lock_path.exists() else 'w+b')
    try:
        if os.name=='nt':
            import msvcrt
            lock.seek(0); lock.write(b'0'); lock.flush(); lock.seek(0); msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    except OSError: sock.close(); lock.close(); print('Сборщик с этой базой уже запущен.',flush=True); return
    handler=RotatingFileHandler(data/'monitor.log',maxBytes=1024*1024,backupCount=3,encoding='utf-8')
    logging.basicConfig(level=logging.WARNING,handlers=[handler]); monitor=Monitor(data); stop=asyncio.Event()
    runner=web.AppRunner(make_app(monitor,stop),access_log=None)
    try:
        await runner.setup(); await web.SockSite(runner,sock).start(); print(f'GPU Monitor {VERSION}: http://127.0.0.1:{args.port}',flush=True); await stop.wait()
    finally: await runner.cleanup(); lock.close(); sock.close()

def run():
    parser=argparse.ArgumentParser(); parser.add_argument('--port',type=int,default=8790); parser.add_argument('--data-dir'); args=parser.parse_args()
    try: asyncio.run(main(args))
    except KeyboardInterrupt: pass
    except Exception:
        logging.exception('Collector startup failed')
        raise

if __name__=='__main__': run()
