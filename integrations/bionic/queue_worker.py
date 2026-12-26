"""One persistent FIFO dispatcher across FLUX/Qwen and all MCP bridge processes."""
import json,time,msvcrt,sys,os
import subprocess
import shutil
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
import server as bridge
from fifo_process import run_or_resume
CONTROL_REVISION = 2
from bionic_control import heartbeat, job_lock, write_json

SERVICES=(bridge.BASE,'http://127.0.0.1:8190','http://127.0.0.1:8195')

def save(path,record):
    write_json(path,record)


def refresh(path, record):
    current=json.loads(path.read_text(encoding='utf-8'))
    record.clear(); record.update(current)
    return record


def pulse():
    heartbeat(bridge.HOME,revision=2)


def busy():
    for base in SERVICES:
        try:q=bridge.api('/queue',base=base,timeout=3)
        except OSError:continue
        if q.get('queue_running') or q.get('queue_pending'):return True
    return False

def release():
    for base in SERVICES:
        try:
            q=bridge.api('/queue',base=base,timeout=3)
            if not q.get('queue_running') and not q.get('queue_pending'):
                bridge.api('/free',{'unload_models':True,'free_memory':True},base=base)
        except OSError:pass

def run_job(path,r):
    if r.get('executor')=='local_3d':
        run_local_3d(path,r)
        return
    base=r['comfyui']
    # Resume the same upstream job after a worker restart; never resubmit a running job.
    if not r.get('upstream_id'):
        while True:
            pulse(); refresh(path,r)
            if r.get('dispatch_status')=='cancelled': return
            if not busy(): break
            time.sleep(2)
        bridge.ensure_comfy(base)
        with job_lock(path, timeout=5):
            refresh(path,r)
            if r.get('dispatch_status')=='cancelled': return
            if r.get('dispatch_status')!='waiting':
                raise RuntimeError('Submission outcome unknown; inspect ComfyUI before retrying')
            release()
            r['dispatch_status']='starting'; save(path,r)
            queued=bridge.api('/prompt',{'prompt':r['workflow'],'client_id':'cuda-fifo'},base=base,timeout=60)
            r.update(upstream_id=queued['prompt_id'],dispatch_status='running',started_at=time.time()); save(path,r)
            print('START',r['job_id'],r['model_key'],flush=True)
    while True:
        pulse()
        h=bridge.api('/history/'+r['upstream_id'],base=base)
        if r['upstream_id'] in h:
            result=h[r['upstream_id']]
            r['dispatch_status']='completed' if result.get('status',{}).get('status_str')=='success' else 'error'
            if any(kind=='execution_interrupted' for kind,_ in result.get('status',{}).get('messages',[])): r['dispatch_status']='cancelled'
            if r['dispatch_status']=='error':r['error']=json.dumps(result.get('status',{}))
            r['finished_at']=time.time();save(path,r)
            release()
            print('FINISH',r['job_id'],r['dispatch_status'],flush=True)
            return
        q=bridge.api('/queue',base=base)
        if not any(j[1]==r['upstream_id'] for j in q.get('queue_running',[])+q.get('queue_pending',[])):
            raise RuntimeError('Submitted job disappeared from service queue and history')
        time.sleep(2)

def run_local_3d(path,r):
    model_key=r.get('model_key')
    models=Path(os.environ.get('GPU_MONITOR_MODELS',str(Path(bridge.HOME)/'models')))
    runtime=models/'hunyuan3d-2.1'/'runtime'/'python.exe'
    if model_key=='hunyuan3d21':
        model_dir=models/'hunyuan3d-2.1'
        command=[str(runtime),str(model_dir/'fifo_infer.py'),'--image',r['image_path'],
                 '--output',r['result_path'],'--weights',str(model_dir/'weights')]
        options=r.get('generation_options',{})
        if options:
            resolution=int(options.get('octree_resolution',256));steps=int(options.get('steps',30));seed=int(options.get('seed',1234))
            if resolution not in (256,384,512) or not 1<=steps<=100 or not 0<=seed<2**32:
                raise ValueError('Invalid Hunyuan per-job options')
            command+=['--octree-resolution',str(resolution),'--steps',str(steps),'--seed',str(seed)]
        cwd=model_dir
    elif model_key=='triposr':
        model_dir=models/'TripoSR'
        command=[str(runtime),str(model_dir/'run.py'),r['image_path'],
                 '--pretrained-model-name-or-path',str(model_dir/'checkpoints'),
                 '--output-dir',r['output_dir'],'--model-save-format','glb','--mc-resolution','256']
        cwd=model_dir
    else:
        raise ValueError('Unsupported local 3D model: '+str(model_key))

    if any(not Path(item).exists() for item in (runtime,command[1],r['image_path'])):
        raise FileNotFoundError('A local 3D runtime, runner or input image is missing')
    resuming=r.get('dispatch_status')=='running'
    if resuming:r['resume_existing_only']=True
    if not resuming:
        while True:
            pulse(); refresh(path,r)
            if r.get('dispatch_status')=='cancelled': return
            if not busy(): break
            time.sleep(2)
        required=float(r.get('gpu_memory_min_gb',6))
        release_attempted=False
        while True:
            pulse(); refresh(path,r)
            if r.get('dispatch_status')=='cancelled': return
            try:
                output=subprocess.run(['nvidia-smi','--query-gpu=memory.free','--format=csv,noheader,nounits'],
                    capture_output=True,text=True,timeout=5,check=True)
                free_gb=int(output.stdout.splitlines()[0].strip())/1024
            except Exception as error:
                raise RuntimeError('Cannot check free GPU memory with nvidia-smi: '+str(error)) from error
            if free_gb>=required: break
            if not release_attempted:
                release()
                release_attempted=True
            time.sleep(10)

        with job_lock(path,timeout=5):
            refresh(path,r)
            if r.get('dispatch_status')=='cancelled': return
            if r.get('dispatch_status')!='waiting':
                raise RuntimeError('3D job state changed before startup')
            r.update(dispatch_status='running',started_at=time.time(),gpu_memory_free_gb=round(free_gb,2))
            save(path,r)
    output_dir=Path(r['output_dir']);output_dir.mkdir(parents=True,exist_ok=True)
    log_path=output_dir/'run.log'
    print('START',r['job_id'],model_key,flush=True)
    process=run_or_resume(path,r,command,cwd,log_path,pulse,refresh,save,job_lock)
    produced=(output_dir/'0'/'mesh.glb') if model_key=='triposr' else Path(r['result_path'])
    if process.returncode!=0 or not produced.is_file():
        raise RuntimeError(f'3D runner failed with exit code {process.returncode}; log: {log_path}')
    if produced.resolve()!=Path(r['result_path']).resolve():
        Path(r['result_path']).parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(produced,r['result_path'])
    with job_lock(path,timeout=5):
        refresh(path,r)
        if r.get('dispatch_status')=='cancelled':return
        r.update(dispatch_status='completed',finished_at=time.time(),error='')
        save(path,r)
    print('FINISH',r['job_id'],'completed',flush=True)

def main():
    lock=(bridge.HOME/'generation-queue.lock').open('a+b')
    lock.seek(0);lock.write(b'0');lock.flush();lock.seek(0)
    try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:return
    # Keep the lock even while idle: requests from different Bionic sessions share this worker.
    while True:
        pulse()
        tasks=[]
        for path in bridge.JOBS.glob('*.json'):
            try:r=json.loads(path.read_text(encoding='utf-8'))
            except (OSError,ValueError):continue
            if r.get('dispatch_status') in ('waiting','starting','running'):tasks.append((path,r))
        tasks.sort(key=lambda item:(0 if item[1].get('upstream_id') else 1,item[1]['created_at']))
        if not tasks:time.sleep(1);continue
        path,r=tasks[0]
        try:run_job(path,r)
        except Exception as e:
            with job_lock(path,timeout=5):
                refresh(path,r)
                if r.get('dispatch_status')!='cancelled':
                    r.update(dispatch_status='error',error=str(e));save(path,r)
            print('ERROR',r['job_id'],str(e),flush=True)
            # On service failure, wait for active queues before starting another task.
            time.sleep(2)

if __name__=='__main__':main()
