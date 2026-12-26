"""Explicit process-level stop/restart of a verified local ComfyUI listener."""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import psutil
_launched_dispatchers=[]


def launch_spec(process, port):
    args=process.cmdline()
    cwd=process.cwd()
    scripts=[(Path(a) if Path(a).is_absolute() else Path(cwd)/a) for a in args[1:] if Path(a).name.lower()=='main.py']
    if not scripts or scripts[0].parent.name.lower()!='comfyui':
        raise ValueError('Процесс порта не подтверждён как ComfyUI main.py')
    try:declared=int(args[args.index('--port')+1]) if '--port' in args else int(next((a.split('=',1)[1] for a in args if a.startswith('--port=')),8188))
    except (ValueError,IndexError):raise ValueError('Не удалось проверить порт запуска ComfyUI')
    if declared!=port or process.pid==os.getpid():raise ValueError('Порт процесса не совпадает с выбранным сервисом')
    try:
        environment=process.environ()
        launch_env={k:environment[k] for k in ('CUDA_VISIBLE_DEVICES','CUDA_DEVICE_ORDER','HIP_VISIBLE_DEVICES','PYTHONPATH','PATH','HF_HOME','TORCH_HOME','PYTORCH_CUDA_ALLOC_CONF') if k in environment}
    except psutil.AccessDenied:launch_env={}
    return dict(pid=process.pid,created=process.create_time(),port=port,args=args,cwd=cwd,exe=process.exe(),launch_env=launch_env)


class Executors:
    def __init__(self, data_dir):
        self.path=Path(data_dir)/'executors.json';self.lock=threading.RLock()
        try:self.profiles=json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError,ValueError):self.profiles={}
        if not isinstance(self.profiles,dict):self.profiles={}
        self.children=[]

    def discover(self, ports):
        found={}; owners={}
        for connection in psutil.net_connections(kind='tcp'):
            if connection.status==psutil.CONN_LISTEN and connection.laddr.port in ports and connection.pid:
                owners.setdefault(connection.laddr.port,set()).add(connection.pid)
        for port,pids in owners.items():
            if len(pids)!=1:continue
            try:found[port]=launch_spec(psutil.Process(next(iter(pids))),port)
            except (psutil.Error,OSError,ValueError):continue
        with self.lock:
            changed=False
            for port,spec in found.items():
                if self.profiles.get(str(port))!=spec:self.profiles[str(port)]=spec;changed=True
            if changed:
                temporary=self.path.with_suffix('.tmp');temporary.write_text(json.dumps(self.profiles,ensure_ascii=False),encoding='utf-8');temporary.replace(self.path)
        return found,owners

    def resolve(self, port, operation):
        found,owners=self.discover([port])
        if port in owners and port not in found:
            raise ValueError('Порт занят неизвестным процессом. Принудительное управление заблокировано')
        if port in found:return found[port]
        with self.lock:spec=self.profiles.get(str(port))
        if operation!='restart' or not spec:raise ValueError('Не найден подтверждённый процесс ComfyUI')
        # A saved command can start a stopped server, never kill a reused PID.
        if not Path(spec['exe']).is_file() or not Path(spec['cwd']).is_dir():raise ValueError('Сохранённый путь запуска недоступен')
        return dict(spec,pid=None,created=None)

    def recheck(self,spec):
        found,owners=self.discover([spec['port']])
        current=found.get(spec['port'])
        if spec['pid'] is None:
            if spec['port'] in owners:raise ValueError('Порт уже занят. Обновите подтверждение')
        elif not current or current['pid']!=spec['pid'] or current['created']!=spec['created']:
            raise ValueError('Процесс ComfyUI изменился. Обновите подтверждение')

    def kill(self,spec):
        self.recheck(spec)
        if spec['pid'] is None:return []
        parent=psutil.Process(spec['pid'])
        targets=parent.children(recursive=True)+[parent]
        # Do not include other ComfyUI servers accidentally started as children.
        excluded=set()
        for process in targets[:-1]:
            try:
                if any(Path(a).name.lower()=='main.py' and Path(a).parent.name.lower()=='comfyui' for a in process.cmdline()):
                    excluded.add(process.pid);excluded.update(p.pid for p in process.children(recursive=True))
            except psutil.NoSuchProcess:pass
        targets=[p for p in targets if p.pid not in excluded]
        identities=[(p,p.create_time()) for p in targets]
        killed=[]
        # Stop the parent first so it cannot create more children.
        for process,created in reversed(identities):
            try:
                if process.create_time()!=created:raise ValueError('PID был переиспользован')
                process.kill();killed.append(process.pid)
            except psutil.NoSuchProcess:pass
        _,alive=psutil.wait_procs(targets,timeout=2)
        if alive:raise RuntimeError('ОС не подтвердила завершение процесса: '+','.join(str(p.pid) for p in alive))
        return killed

    def start(self,spec,log_dir):
        _,owners=self.discover([spec['port']])
        if spec['port'] in owners:raise ValueError('Порт уже занят; второй процесс не запускается')
        # Never invoke a shell or reconstruct a command from user-provided strings.
        environment=dict(os.environ);environment.update(spec.get('launch_env',{}));environment=spec.get('environment',environment)
        with (Path(log_dir)/('comfy-restart-'+str(spec['port'])+'.log')).open('ab') as log:
            child=subprocess.Popen(spec['args'],executable=spec['exe'],cwd=spec['cwd'],env=environment,stdin=subprocess.DEVNULL,
                stdout=log,stderr=log,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            self.children=[p for p in self.children if p.poll() is None]+[child]
            return child.pid


class DispatcherPause:
    """Pause only the dispatcher for this Bionic root, not its ComfyUI children.

    Hold its existing singleton file lock during recovery. Newly submitted jobs
    stay on disk; a concurrent MCP cannot start another dispatcher meanwhile.
    """
    def __init__(self,root):self.root=Path(root) if root else None;self.saved=[];self.stream=None
    def pause(self):
        if self.root is None:return
        worker=(self.root/'queue_worker.py').resolve()
        if not worker.is_file():return
        for process in psutil.process_iter(['cmdline']):
            try:
                args=process.info['cmdline'] or []
                if any(Path(a).resolve()==worker for a in args if a.endswith('queue_worker.py')):
                    self.saved.append(dict(args=args,exe=process.exe(),cwd=process.cwd(),environment=process.environ()))
                    process.kill();process.wait(2)
            except psutil.NoSuchProcess:continue
        if os.name=='nt':
            import msvcrt
            path=self.root/'generation-queue.lock';self.stream=path.open('r+b' if path.exists() else 'w+b')
            self.stream.seek(0,2)
            if self.stream.tell()==0:self.stream.write(b'0');self.stream.flush()
            self.stream.seek(0)
            try:msvcrt.locking(self.stream.fileno(),msvcrt.LK_NBLCK,1)
            except OSError:
                self.stream.close();self.stream=None
                raise ValueError('Другой диспетчер уже начал работу. Операция отменена')
    def resume(self):
        if self.stream:
            import msvcrt
            self.stream.seek(0);msvcrt.locking(self.stream.fileno(),msvcrt.LK_UNLCK,1);self.stream.close();self.stream=None
        for spec in self.saved[:1]:
            with (self.root/'queue-worker.log').open('ab') as log:
                child=subprocess.Popen(spec['args'],executable=spec['exe'],cwd=spec['cwd'],env=spec['environment'],stdin=subprocess.DEVNULL,
                    stdout=log,stderr=log,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                _launched_dispatchers[:]=[p for p in _launched_dispatchers if p.poll() is None]+[child]
        self.saved=[]
