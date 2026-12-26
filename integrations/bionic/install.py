"""Install protocol v1; optionally replace only an idle dispatcher process.

Never stops ComfyUI. Active or queued jobs defer dispatcher activation.
Usage: runtime/python.exe integrations/bionic/install.py --root PATH --activate-idle
"""
import argparse
from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.request
import psutil
import textwrap


def active_jobs(root):
    for path in (root/'jobs').glob('*.json'):
        row=json.loads(path.read_text(encoding='utf-8'))
        if row.get('dispatch_status') in ('waiting','starting','running'): return True
    return False


def patch_worker(text):
    if 'CONTROL_REVISION = 2' in text:return text
    if 'def pulse():' not in text or 'def busy():' not in text:raise ValueError('Неизвестный цикл CUDA FIFO; файл не изменён')
    text=text.replace('import server as bridge','import server as bridge\nfrom fifo_process import run_or_resume\nCONTROL_REVISION = 2',1)
    a=text.index('def pulse():');b=text.index('\n\ndef busy():',a)
    text=text[:a]+"def pulse():\n    heartbeat(bridge.HOME,revision=2)\n"+text[b:]
    if 'def run_local_3d' in text:
        a=text.index('def run_local_3d');start=text.index('    while True:\n',a);end=text.index('    output_dir=Path',start)
        text=text[:start]+"    resuming=r.get('dispatch_status')=='running'\n    if resuming:r['resume_existing_only']=True\n    if not resuming:\n"+textwrap.indent(text[start:end],'    ')+text[end:]
        old="""    with log_path.open('ab') as log:
        process=subprocess.Popen(command,cwd=str(cwd),stdout=log,stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
        while process.poll() is None:
            pulse();time.sleep(2)
"""
        if text.count(old)!=1:raise ValueError('Неизвестный запуск 3D; диспетчер не перезаписан')
        text=text.replace(old,'    process=run_or_resume(path,r,command,cwd,log_path,pulse,refresh,save,job_lock)\n')
        text=text.replace("        r.update(dispatch_status='completed',finished_at=time.time(),error='')","        if r.get('dispatch_status')=='cancelled':return\n        r.update(dispatch_status='completed',finished_at=time.time(),error='')")
    return text.replace("'client_id':'bionic-serial-queue'","'client_id':'cuda-fifo'")


def stop_idle(workers,root):
    for process in workers:
        process.suspend()
        try:
            if active_jobs(root):return False
            process.terminate();process.wait(5)
        finally:
            if process.is_running():process.resume()
    return True


def install(root,activate=False):
    root=Path(root).resolve(); source=Path(__file__).resolve().parent
    worker=root/'queue_worker.py'; server=root/'server.py'
    if not worker.is_file() or not server.is_file() or not (root/'jobs').is_dir():
        raise ValueError('Ожидается каталог Bionic с queue_worker.py, server.py и jobs')
    original=worker.read_text(encoding='utf-8')
    if 'def run_job(path,r):' not in original or 'generation-queue.lock' not in original:
        raise ValueError('Неизвестный диспетчер: автоматическая установка отменена')
    upgraded=patch_worker(original)
    original_server=server.read_text(encoding='utf-8');text=original_server
    marker="        if dispatch == 'error':"
    if "        if dispatch == 'cancelled':" not in text:
        if text.count(marker)!=1: raise ValueError('Неизвестный формат обработчика результатов Bionic')
        text=text.replace(marker,"        if dispatch == 'cancelled':\n            return CallToolResult(content=[TextContent(type='text',text='Task cancelled: '+job_id)])\n"+marker)
    backup=root/('gpu-monitor-backup-'+datetime.now().strftime('%Y%m%d-%H%M%S-%f'));backup.mkdir()
    for name in ('queue_worker.py','bionic_control.py','fifo_process.py','server.py'):
        if (root/name).exists():shutil.copy2(root/name,backup/name)
    for name in ('bionic_control.py','fifo_process.py'):
        temporary=root/(name+'.upgrade-tmp');shutil.copyfile(source/name,temporary);temporary.replace(root/name)
    temporary=root/'queue_worker.py.upgrade-tmp';temporary.write_text(upgraded,encoding='utf-8');temporary.replace(worker)
    if text!=original_server:
        temporary=root/'server.py.upgrade-tmp';temporary.write_text(text,encoding='utf-8');temporary.replace(server)
    result=dict(installed=True,activated=False,backup=str(backup))
    if not activate: return result
    workers=[]
    for process in psutil.process_iter(['cmdline','exe']):
        try:
            args=process.info['cmdline'] or []
            if any(Path(arg).resolve()==worker for arg in args if arg.endswith('queue_worker.py')):
                workers.append(process)
        except (psutil.Error,OSError,ValueError):continue
    if len(workers)>1:raise RuntimeError('Несколько диспетчеров: активация отложена')
    if not workers:
        result['reason']='Поддержка активируется при следующем штатном запуске диспетчера';return result
    if active_jobs(root):result['reason']='В очереди есть задачи; активация после завершения';return result
    for port in (8188,8190,8195):
        try:
            opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f'http://127.0.0.1:{port}/queue',timeout=2) as response:q=json.load(response)
            if q.get('queue_running') or q.get('queue_pending'):
                result['reason']='ComfyUI занят; активация отложена';return result
        except OSError:pass
    if active_jobs(root):result['reason']='Появились новые задачи; активация отложена';return result
    python=workers[0].exe();arguments=workers[0].cmdline();environment=workers[0].environ()
    if not stop_idle(workers,root):
        result['reason']='Появились новые задачи; диспетчер оставлен работать';return result
    with (root/'queue-worker.log').open('ab') as log:
        process=subprocess.Popen(arguments,executable=python,cwd=root,env=environment,stdin=subprocess.DEVNULL,stdout=log,stderr=log,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    for _ in range(30):
        try:
            lease=json.loads((root/'monitor-control.json').read_text(encoding='utf-8'))
            if lease.get('pid')==process.pid and lease.get('protocol')==1 and lease.get('revision',0)>=2:
                result.update(activated=True,pid=process.pid);return result
        except (OSError,ValueError):pass
        if process.poll() is not None:raise RuntimeError('Диспетчер не запустился; проверьте queue-worker.log')
        time.sleep(.2)
    raise RuntimeError('Нет подтверждения активации; проверьте диспетчер')


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--root',required=True);parser.add_argument('--activate-idle',action='store_true')
    args=parser.parse_args();print(json.dumps(install(args.root,args.activate_idle),ensure_ascii=False,indent=2))
