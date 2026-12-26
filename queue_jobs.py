"""CUDA FIFO job records and OS identities; no automatic replay of work."""
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
import uuid
import subprocess
import contextlib
import psutil
from bionic_control import job_path,job_lock,write_json
from process_memory import can_query_memory

ACTIVE={'waiting','starting','running'}
_children=[]


def ensure_worker(root):
    root=Path(root).resolve();worker=root/'queue_worker.py'
    lease=json.loads((root/'monitor-control.json').read_text(encoding='utf-8'))
    try:
        current=psutil.Process(int(lease['pid']))
        if any(Path(a).resolve()==worker for a in current.cmdline() if a.endswith('queue_worker.py')):return
    except (psutil.Error,OSError,ValueError,KeyError):pass
    for process in psutil.process_iter(['cmdline']):
        try:
            if any(Path(a).resolve()==worker for a in process.info['cmdline'] or [] if a.endswith('queue_worker.py')):return
        except (psutil.Error,OSError):continue
    lease=json.loads((root/'monitor-control.json').read_text(encoding='utf-8'));launcher=lease.get('launcher',{})
    python=Path(launcher.get('python',''))
    if python.name.lower() not in ('python.exe','pythonw.exe') or not python.is_file() or not worker.is_file():raise ValueError('Повтор сохранён, но нет проверенного запуска диспетчера CUDA FIFO')
    environment=dict(os.environ);environment.update({k:v for k,v in launcher.get('environment',{}).items() if k in ('CUDA_VISIBLE_DEVICES','CUDA_DEVICE_ORDER')})
    with (root/'queue-worker.log').open('ab') as log:
        child=subprocess.Popen([str(python),'-s',str(worker)],cwd=root,env=environment,stdin=subprocess.DEVNULL,stdout=log,stderr=log,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    _children[:]=[p for p in _children if p.poll() is None]+[child]


def identity(process):
    return dict(pid=process.pid,created=process.create_time(),exe=process.exe(),args=process.cmdline(),cwd=process.cwd())


def recheck(spec):
    process=psutil.Process(spec['pid'])
    if process.create_time()!=spec['created'] or os.path.normcase(process.exe())!=os.path.normcase(spec['exe']) or process.cmdline()!=spec['args']:
        raise ValueError('Процесс изменился. Обновите подтверждение')
    return process


def kill(spec):
    process=recheck(spec);targets=process.children(recursive=True)+[process]
    identities=[(p,p.create_time()) for p in targets];stopped=[]
    for child,created in reversed(identities):
        try:
            if child.create_time()!=created:raise ValueError('PID был переиспользован')
            child.kill();stopped.append(child.pid)
        except psutil.NoSuchProcess:pass
    _,alive=psutil.wait_procs(targets,timeout=3)
    if alive:raise RuntimeError('ОС не подтвердила завершение процесса')
    return stopped


def local_process(record):
    if record.get('executor')!='local_3d':raise ValueError('Исполнитель не поддерживает адресное управление процессом')
    candidates=[]
    expected_pid=record.get('process_pid');started=record.get('started_at')
    try:processes=[psutil.Process(int(expected_pid))] if expected_pid else psutil.process_iter(['pid'])
    except psutil.NoSuchProcess:raise ValueError('Процесс задачи уже завершился')
    for process in processes:
        try:
            if not can_query_memory(process.pid):continue
            if process.name().lower() not in ('python.exe','pythonw.exe','python'):continue
            args=process.cmdline();paths={os.path.normcase(os.path.normpath(a)) for a in args}
            if not any(Path(a).name.lower() in ('fifo_infer.py','run.py') for a in args):continue
            if os.path.normcase(os.path.normpath(record['image_path'])) not in paths:continue
            output=record['output_dir'] if record.get('model_key')=='triposr' else record['result_path']
            if os.path.normcase(os.path.normpath(output)) not in paths:continue
            if str(record['job_id']).lower() not in ' '.join(args).lower():continue
            spec=identity(process)
            if record.get('process_created') is not None and spec['created']!=record['process_created']:continue
            if started and spec['created']<started-5:continue
            candidates.append(spec)
        except (psutil.Error,OSError):continue
    if len(candidates)!=1:raise ValueError('Не найден единственный подтверждённый процесс этой задачи CUDA FIFO')
    return candidates[0]


def record_stamp(record):
    fields=('job_id','dispatch_status','upstream_id','workflow','model_key','executor','image_path','result_path','output_dir','generation_options','process_pid','process_created','cancel_requested_at')
    return hashlib.sha256(json.dumps({k:record.get(k) for k in fields},sort_keys=True).encode()).hexdigest()


def read_record(root,job_id,lock=True):
    path=job_path(root,job_id)
    with (job_lock(path) if lock else contextlib.nullcontext()):record=json.loads(path.read_text(encoding='utf-8'))
    if record.get('job_id')!=job_id:raise ValueError('job_id не совпадает с записью CUDA FIFO')
    return record


def cancel_record(root,job_id,stamp):
    path=job_path(root,job_id)
    with job_lock(path):
        record=json.loads(path.read_text(encoding='utf-8'))
        if record_stamp(record)!=stamp:raise ValueError('Состояние задания изменилось. Обновите подтверждение')
        record.update(dispatch_status='cancelled',finished_at=time.time(),cancel_requested_at=time.time(),cancel_source='gpu-monitor-ai',error='')
        write_json(path,record)
    return record


def clone(root,record,new_id=None):
    root=Path(root);new=copy.deepcopy(record);old_id=record['job_id'];new_id=new_id or str(uuid.uuid4())
    target=job_path(root,new_id)
    if target.exists():raise ValueError('Повторная задача уже существует; дубликат не создан')
    for key in list(new):
        if key.startswith(('process_','cancel_','gpu_memory_')) or key in ('upstream_id','started_at','finished_at','outputs','error','history'):
            new.pop(key,None)
    new.update(job_id=new_id,created_at=time.time(),dispatch_status='waiting',restarted_from=old_id,submitted_by='GPU Monitor AI')
    if new.get('executor')=='local_3d':
        image=Path(record['image_path'])
        if not image.is_file():raise ValueError('Исходное изображение 3D больше не доступно')
        assets=root/'jobs'/'assets';assets.mkdir(exist_ok=True)
        copied=assets/(new_id+image.suffix);shutil.copy2(image,copied);new['image_path']=str(copied)
        work=Path(record['output_dir'])
        if work.name!=old_id:raise ValueError('Неизвестный формат каталога результатов 3D')
        new['output_dir']=str(work.parent/new_id)
        result=Path(record['result_path']);new['result_path']=str(result.with_name(result.stem.replace(old_id,new_id)+result.suffix))
        if new['result_path']==record['result_path']:raise ValueError('Нельзя перезаписать исходный результат 3D')
    elif not isinstance(new.get('workflow'),dict) or not new['workflow']:
        raise ValueError('Исходный граф ComfyUI не сохранён')
    with job_lock(target):
        if target.exists():raise ValueError('Повторная задача уже существует')
        write_json(target,new)
    return new
