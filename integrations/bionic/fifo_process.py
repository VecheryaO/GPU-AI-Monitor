"""Track and resume a CUDA FIFO child without submitting it twice."""
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
import psutil


def match(process,command):
    return process.cmdline()==command and Path(process.exe()).resolve()==Path(command[0]).resolve()


def run_or_resume(path,record,command,cwd,log_path,pulse,refresh,save,job_lock):
    process=None;child=None
    if record.get('process_pid'):
        try:
            process=psutil.Process(record['process_pid'])
            if process.create_time()!=record.get('process_created') or not match(process,command):
                raise RuntimeError('FIFO process identity changed; automatic replay blocked')
        except psutil.NoSuchProcess:
            if isinstance(record.get('process_exit_code'),int):return SimpleNamespace(returncode=record['process_exit_code'])
            raise RuntimeError('FIFO child exited outside observation; inspect output, no automatic replay')
    else:
        # Legacy running records have no PID; adopt only an exact command.
        candidates=[]
        for candidate in psutil.process_iter(['pid','name']):
            try:
                if (candidate.info['name'] or '').lower() not in ('python.exe','pythonw.exe','python'):continue
                if match(candidate,command):candidates.append(candidate)
            except (psutil.Error,OSError):continue
        if len(candidates)>1:raise RuntimeError('Multiple matching FIFO children; automatic replay blocked')
        if candidates:process=candidates[0]
        elif record.get('process_launch_attempted') or record.get('resume_existing_only'):
            raise RuntimeError('Previous FIFO submission outcome unknown; automatic replay blocked')
        else:
            with job_lock(path,timeout=5):
                refresh(path,record)
                if record.get('dispatch_status')=='cancelled':return SimpleNamespace(returncode=-1)
                record['process_launch_attempted']=True;save(path,record)
                with Path(log_path).open('ab') as log:
                    child=subprocess.Popen(command,cwd=str(cwd),stdout=log,stderr=subprocess.STDOUT,stdin=subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                process=psutil.Process(child.pid)
                record.update(process_pid=process.pid,process_created=process.create_time(),process_args=command,process_exe=process.exe(),process_log=str(log_path))
                save(path,record)
    with job_lock(path,timeout=5):
        refresh(path,record)
        if record.get('dispatch_status')=='cancelled':return SimpleNamespace(returncode=-1)
        record.update(process_pid=process.pid,process_created=process.create_time(),process_args=command,process_exe=process.exe(),process_log=str(log_path))
        save(path,record)
    while True:
        pulse()
        if child:
            code=child.poll()
            if code is not None:break
        else:
            try:code=process.wait(timeout=2);break
            except psutil.TimeoutExpired:pass
        time.sleep(.2)
    with job_lock(path,timeout=5):
        refresh(path,record)
        record.update(process_exit_code=code,process_exited_at=time.time());save(path,record)
    return SimpleNamespace(returncode=code)
