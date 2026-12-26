"""Close only NVIDIA overlay executables, never driver containers or AI jobs."""
import os
import ntpath
import psutil


def allowed(exe):
    path=ntpath.normcase(ntpath.normpath(exe))
    roots={os.environ.get('ProgramFiles',r'C:\Program Files'),os.environ.get('ProgramFiles(x86)',r'C:\Program Files (x86)')}
    relative=(r'NVIDIA Corporation\NVIDIA App\CEF\NVIDIA Overlay.exe',r'NVIDIA Corporation\NVIDIA GeForce Experience\NVIDIA Share.exe')
    return any(path==ntpath.normcase(ntpath.join(root,name)) for root in roots for name in relative)


def scan():
    rows=[]
    for process in psutil.process_iter(['pid','name'],ad_value=None):
        if (process.info.get('name') or '').lower() not in ('nvidia overlay.exe','nvidia share.exe'):continue
        try:
            if allowed(process.exe()):rows.append(dict(pid=process.pid,created=process.create_time()))
        except (psutil.Error,OSError):continue
    return rows


def close():
    targets=scan();killed=[];errors=[];waiting=[]
    for target in targets:
        try:
            process=psutil.Process(target['pid'])
            if process.create_time()!=target['created'] or not allowed(process.exe()):continue
            process.kill();waiting.append(process);killed.append(process.pid)
        except psutil.NoSuchProcess:pass
        except (psutil.Error,OSError):errors.append('PID '+str(target['pid'])+': недостаточно доступа для завершения')
    if waiting:psutil.wait_procs(waiting,timeout=3)
    remaining=scan()
    return dict(killed_pids=killed,remaining=remaining,errors=errors,
        message=('Оверлей всё ещё работает или запущен повторно NVIDIA App.' if remaining else 'NVIDIA Overlay закрыт.' if targets else 'NVIDIA Overlay уже закрыт.')+(' '+ '; '.join(errors) if errors else ''))
