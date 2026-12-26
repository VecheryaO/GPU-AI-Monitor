"""Recognize AI executors among GPU processes; ordinary Windows apps excluded."""
import os
from pathlib import Path
import secrets
import subprocess
import time
import psutil
from process_memory import can_query_memory
from queue_jobs import identity,recheck,kill

ENGINES={'llama-server.exe','llama-cli.exe','llm-engine.exe','ollama.exe','ollama_llama_server.exe','vllm.exe'}
TOKENS=('comfyui','hunyuan','triposr','whisper','diffusion','vllm','qwen','ace_step','flux','torchrun','transformers')
_framework_cache={}


def framework(process,spec):
    name=Path(spec['exe']).name.lower();path=spec['exe'].lower().replace('\\','/')
    if name not in ('python.exe','pythonw.exe','lm studio.exe','bionic.exe') and '/ai/' not in path and '/models/' not in path:return None
    key=(spec['pid'],spec['created']);previous=_framework_cache.get(key)
    if previous and time.monotonic()-previous[0]<30:return previous[1]
    names={Path(item.path).name.lower() for item in process.memory_maps()}
    kind='ИИ / CUDA runtime' if any(n.startswith(('torch_cuda','ggml-cuda','llama','nvinfer','onnxruntime_providers_cuda','tensorflow')) for n in names) else None
    _framework_cache[key]=(time.monotonic(),kind)
    if len(_framework_cache)>256:_framework_cache.pop(next(iter(_framework_cache)))
    return kind


def classify(exe,args):
    name=Path(exe).name.lower()
    if any(a.startswith('--type=') for a in args):return None
    if name in ENGINES:return 'LLM'
    if name not in ('python.exe','pythonw.exe','python'):return None
    scripts=' '.join(a.lower().replace('\\','/') for a in args[1:] if a.endswith('.py'))
    if '-m' in args:
        index=args.index('-m')
        if index+1<len(args):scripts+=' '+args[index+1].lower()
    if 'comfyui' in scripts:return 'ComfyUI'
    if any(token in scripts for token in TOKENS):return 'ИИ / CUDA'
    if '/models/' in scripts:return 'ИИ / модель'
    return None


def scan(gpu_processes,memory=None):
    rows=[];seen=set();memory={p['pid']:p for p in (memory or {}).get('items',[])}
    candidates=list(gpu_processes)+[p for p in memory.values() if (p.get('gpu_dedicated_bytes') or 0)>0]
    for gpu in candidates:
        pid=gpu['pid']
        if pid in seen or pid==os.getpid() or not can_query_memory(pid):continue
        seen.add(pid)
        try:
            process=psutil.Process(pid);spec=identity(process);kind=classify(spec['exe'],spec['args']) or framework(process,spec)
            if not kind:continue
            sample=memory.get(pid,{})
            if sample.get('created')!=spec['created']:sample={}
            model=None
            for index,arg in enumerate(spec['args'][:-1]):
                if arg in ('--model','--model-path') or (arg=='-m' and Path(spec['exe']).name.lower() not in ('python','python.exe','pythonw.exe')):
                    model=Path(spec['args'][index+1]).name;break
            if model is None:
                model=next((Path(a.split('=',1)[1]).name for a in spec['args'] if a.startswith(('--model=','--model-path='))),None)
            restartable='-c' not in spec['args'] and not any(a.startswith(('--fd','--ipc','--pipe','--server-fd','--parent-pid','--type=','--multiprocessing-fork')) for a in spec['args']) and Path(spec['exe']).name.lower()!='llm-engine.exe'
            rows.append(dict(pid=pid,created=spec['created'],name=Path(spec['exe']).name,model=model,kind=kind,exe=spec['exe'],memory_bytes=sample.get('gpu_dedicated_bytes'),ram_bytes=sample.get('ram_bytes'),can_restart=restartable,reason='' if restartable else 'Исполнитель управляется приложением через IPC; повтор запуска командой ненадёжен'))
        except (psutil.Error,OSError):continue
    return rows


class Controls:
    def __init__(self,data_dir):self.directory=Path(data_dir);self.tokens={};self.children=[]
    def preview(self,operation,pid,created,gpu_processes,memory=None):
        if operation not in ('kill','restart'):raise ValueError('Неизвестная операция ИИ-процесса')
        row=next((r for r in scan(gpu_processes,memory) if r['pid']==pid and r['created']==created),None)
        if not row:raise ValueError('Процесс больше не подтверждён как ИИ-исполнитель GPU')
        if row['kind']=='ComfyUI':raise ValueError('Для ComfyUI используйте управление его сервисом или заданием')
        if operation=='restart' and not row['can_restart']:raise ValueError(row['reason'])
        process=psutil.Process(pid);spec=identity(process)
        try:spec['environment']=process.environ()
        except psutil.AccessDenied:
            if operation=='restart':raise ValueError('Не удалось сохранить среду ИИ-исполнителя; используйте его исходное приложение для запуска')
        token=secrets.token_urlsafe(32);self.tokens={k:v for k,v in self.tokens.items() if v['expires']>time.time()}
        self.tokens[token]=dict(operation=operation,spec=spec,expires=time.time()+45)
        return dict(token=token,job_route='ai',operation=operation,executor=row['kind'],pid=pid,affected=[],warning='Завершается весь ИИ-исполнитель и его дочерние процессы. Все его запросы и контекст прервутся. Повтор отдельных запросов не выполняется; управляющее приложение может восстановить процесс.'+(' Будет повторена исходная команда запуска.' if operation=='restart' else ''))
    def execute(self,token):
        plan=self.tokens.pop(token,None)
        if not plan or plan['expires']<time.time():raise ValueError('Подтверждение истекло')
        spec=plan['spec'];recheck(spec);pids=kill(spec);new_pid=None
        if plan['operation']=='restart':
            # A supervisor may already have restored the same executor.
            for process in psutil.process_iter(['pid']):
                try:
                    if not can_query_memory(process.pid):continue
                    if process.exe()==spec['exe'] and process.cmdline()==spec['args']:new_pid=process.pid;break
                except (psutil.Error,OSError):continue
            if new_pid is None:
                with (self.directory/('ai-restart-'+str(spec['pid'])+'.log')).open('ab') as log:
                    child=subprocess.Popen(spec['args'],executable=spec['exe'],cwd=spec['cwd'],env=spec.get('environment'),stdin=subprocess.DEVNULL,stdout=log,stderr=log,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                self.children=[p for p in self.children if p.poll() is None]+[child];new_pid=child.pid
        return dict(message='ИИ-процесс завершён.' if new_pid is None else 'Команда ИИ-исполнителя запущена, PID '+str(new_pid)+'. Готовность модели и успешность запросов нужно проверить.',killed_pids=pids,new_pid=new_pid)
