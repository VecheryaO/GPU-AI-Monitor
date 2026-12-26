"""Explicit kill/requeue plans for CUDA FIFO AI jobs."""
import asyncio
import copy
import json
import secrets
import time
import uuid
from pathlib import Path
from aiohttp import web,ClientSession,ClientTimeout
from bionic_control import write_json
from executor_control import DispatcherPause
import queue_jobs


class JobControls:
    def __init__(self,monitor):self.monitor=monitor;self.tokens={}
    def root(self):return Path(self.monitor.settings['bionic_path'])
    def require_control(self):
        if not self.monitor.settings['bionic_path']:raise ValueError('Подключите каталог CUDA FIFO в настройках')
        try:lease=json.loads((self.root()/'monitor-control.json').read_text(encoding='utf-8'))
        except (OSError,ValueError):lease={}
        try:ready='CONTROL_REVISION = 2' in (self.root()/'queue_worker.py').read_text(encoding='utf-8') and (self.root()/'fifo_process.py').is_file()
        except OSError:ready=False
        if lease.get('revision',0)<2 and not ready:raise ValueError('Нужен обновлённый диспетчер CUDA FIFO с поддержкой процессов 3D')
    async def preview(self,operation,key):
        m=self.monitor
        if operation not in ('kill','restart_job'):raise ValueError('Неизвестное действие с заданием')
        if m.cache.get('restored_session'):raise ValueError('Управление из архива недоступно')
        if m.executor_busy:raise ValueError('Дождитесь предыдущего действия')
        if operation=='kill' and not key.startswith('bionic:'):
            result=await m.executor_preview('kill',key=key)
            result.update(job_route='executor')
            return result
        self.require_control()
        raw=m.store.db.execute('SELECT data FROM jobs WHERE key=?',(key,)).fetchone()
        row=next((j for j in m.cache.get('jobs',[]) if j['key']==key),None) or (json.loads(raw[0]) if raw else None)
        if not row:raise ValueError('Задание не найдено')
        if operation=='kill' and row['status'] not in queue_jobs.ACTIVE:raise ValueError('Задание уже завершено')
        fifo=key.startswith('bionic:')
        if fifo:
            record=await asyncio.to_thread(queue_jobs.read_record,self.root(),row['job_id'],False)
            row['status']=record['dispatch_status']
            row['prompt_id']=record.get('upstream_id')
            if record.get('comfyui'):row['port']=str(record['comfyui']).rsplit(':',1)[-1]
            if operation=='kill' and row['status'] not in queue_jobs.ACTIVE:raise ValueError('Задание уже завершено')
        else:
            payload=m.store.db.execute('SELECT data FROM job_payloads WHERE key=?',(key,)).fetchone()
            if not payload and operation=='restart_job':
                async with ClientSession(timeout=ClientTimeout(total=2),trust_env=False) as session:
                    history=await m.fetch(session,int(row['port']),'/history/'+row['prompt_id'])
                entry=(history or {}).get(row['prompt_id'],{});prompt=entry.get('prompt',[])
                if len(prompt)>2:m.save_payload(key,prompt[2])
                payload=m.store.db.execute('SELECT data FROM job_payloads WHERE key=?',(key,)).fetchone()
            graph=json.loads(payload[0])['workflow'] if payload else {}
            record=dict(job_id=row['job_id'],model_key=row['model'],workflow=graph,comfyui='http://127.0.0.1:'+str(row['port']),dispatch_status=row['status'])
        if record.get('executor')!='local_3d':
            allowed={'http://127.0.0.1:'+str(p) for p in m.settings['ports']}|{'http://localhost:'+str(p) for p in m.settings['ports']}
            if record.get('comfyui') not in allowed:raise ValueError('Исполнитель ComfyUI не входит в локальные настройки')
            if operation=='restart_job' and not record.get('workflow'):raise ValueError('Исходный граф задания недоступен; автоматический повтор заблокирован')
        elif operation=='restart_job':
            if record.get('model_key') not in ('hunyuan3d21','triposr') or not Path(record.get('image_path','')).is_file():raise ValueError('Исходные параметры 3D недоступны')
            if Path(record.get('output_dir','')).name!=record['job_id'] or record['job_id'] not in Path(record.get('result_path','')).stem:raise ValueError('Неизвестный формат путей 3D; исходная задача не остановлена')
        active=row['status'] in queue_jobs.ACTIVE
        uncertain=active and record.get('executor')!='local_3d' and row['status']=='starting' and not row.get('prompt_id')
        if active and (row.get('prompt_id') or uncertain):
            result=await m.executor_preview('restart' if operation=='restart_job' else 'kill',key=None if uncertain else key,port=int(str(record['comfyui']).rsplit(':',1)[-1]) if uncertain else None)
            plan=m.force_tokens[result['token']]
            if uncertain:
                plan.update(key=key,submission_unknown=True)
                result['warning']+=' Исход отправки этой задачи неизвестен. Для остановки возможного старого запуска завершается весь процесс сервиса.'
            if fifo:plan.update(fifo_job_id=record['job_id'],fifo_stamp=queue_jobs.record_stamp(record))
            if operation=='restart_job':plan.update(clone_record=copy.deepcopy(record),new_job_id=str(uuid.uuid4()))
            result.update(job_route='executor',job_id=row['job_id'])
            if operation=='restart_job':result['warning']+=' Выбранное задание будет поставлено новым job_id в конец CUDA FIFO; остальные прерванные задания автоматически не повторяются.'
            return result
        spec=await asyncio.to_thread(queue_jobs.local_process,record) if active and record.get('executor')=='local_3d' and row['status']!='waiting' else None
        token=secrets.token_urlsafe(32);self.tokens={k:v for k,v in self.tokens.items() if v['expires']>time.time()}
        self.tokens[token]=dict(operation=operation,key=key,row=copy.deepcopy(row),record=copy.deepcopy(record),stamp=queue_jobs.record_stamp(record),spec=spec,fifo=fifo,expires=time.time()+45,new_id=str(uuid.uuid4()))
        warning='Будет завершён только подтверждённый процесс ИИ-задачи и его дочерние процессы; незавершённый результат теряется.' if spec else 'Ожидающее задание будет отменено до запуска.' if active else 'Исходное задание остаётся в истории.'
        if operation=='restart_job':warning+=' Новый job_id будет поставлен в конец CUDA FIFO с прежними параметрами. Это повторная генерация и расход GPU.'
        return dict(token=token,job_route='job',operation=operation,executor=record.get('executor','comfyui'),pid=spec['pid'] if spec else None,job_id=row['job_id'],affected=[dict(job_id=row['job_id'],model=row['model'])],warning=warning)
    async def execute(self,token,route):
        m=self.monitor
        if route=='executor':
            plan=m.force_tokens.get(token,{})
            if plan.get('clone_record') or plan.get('fifo_job_id'):self.require_control()
            return await m.executor_execute(token)
        plan=self.tokens.pop(token,None)
        if not plan or plan['expires']<time.time():raise ValueError('Подтверждение истекло')
        if m.cache.get('restored_session') or m.executor_busy:raise ValueError('Действие сейчас недоступно')
        self.require_control();m.executor_busy.add('cuda-fifo')
        dispatcher=DispatcherPause(self.root());row=plan['row'];queued=None
        action=m.store.action(row,'force_sending' if plan['operation']=='kill' else 'restarting','Действие CUDA FIFO')
        try:
            if plan['spec']:await asyncio.to_thread(dispatcher.pause)
            if plan['fifo']:
                current=await asyncio.to_thread(queue_jobs.read_record,self.root(),row['job_id'])
                if queue_jobs.record_stamp(current)!=plan['stamp']:raise ValueError('Задание изменилось. Обновите подтверждение')
            if plan['spec']:await asyncio.to_thread(queue_jobs.kill,plan['spec'])
            if row['status'] in queue_jobs.ACTIVE:
                if plan['fifo']:await asyncio.to_thread(queue_jobs.cancel_record,self.root(),row['job_id'],plan['stamp'])
                row.update(status='cancelled',finished=time.time(),can_cancel=False,can_force=False,health=None);m.store.job(row)
                m.cache['jobs']=[j for j in m.cache.get('jobs',[]) if j['key']!=row['key']]
            if plan['operation']=='restart_job':
                queued=await asyncio.to_thread(queue_jobs.clone,self.root(),plan['record'],plan['new_id'])
                m.store.action(row,'restarted','Повтор поставлен в CUDA FIFO, job_id '+queued['job_id'],action['id'])
            else:m.store.action(row,'force_killed','ИИ-задача остановлена, подтверждено ОС/записью очереди',action['id'])
            return dict(message='Новая задача поставлена в конец CUDA FIFO: '+queued['job_id'] if queued else 'Задача CUDA FIFO остановлена.',new_job_id=queued['job_id'] if queued else None)
        except Exception as error:
            m.store.action(row,'restart_failed' if plan['operation']=='restart_job' else 'force_failed',str(error),action['id'])
            raise web.HTTPConflict(text=str(error))
        finally:
            try:
                await asyncio.to_thread(dispatcher.resume)
                if queued:await asyncio.to_thread(queue_jobs.ensure_worker,self.root())
            finally:m.executor_busy.discard('cuda-fifo');m.cache['actions']=m.store.actions()
