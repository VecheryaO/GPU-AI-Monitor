"""Read-only 24h observation of the running GPU Monitor and its error log."""
import argparse
from datetime import datetime,timedelta,timezone
import json
import os
from pathlib import Path
import psutil
import statistics
import time
import urllib.request
from urllib.parse import urlsplit
import sys
sys.path.insert(0,str(Path(__file__).resolve().parent))
from version import VERSION, CHANNEL

TZ=timezone(timedelta(hours=3))
def stamp(t):return datetime.fromtimestamp(t,TZ).isoformat(timespec='seconds')
def atomic(path,data):
    tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8');tmp.replace(path)
def collector(expected_port):
    for p in psutil.process_iter(['pid','name','cmdline']):
        try:
            cmd=p.info['cmdline'] or []
            if (p.info['name'] or '').lower() not in ('python.exe','pythonw.exe'):continue
            if not any(Path(a).name=='service.py' for a in cmd):continue
            port=cmd[cmd.index('--port')+1] if '--port' in cmd else '8790'
            if port==str(expected_port):p.cpu_percent();return p
        except (psutil.Error,ValueError,IndexError):continue
    return None

def run(args):
    folder=Path(args.output).resolve();folder.mkdir(parents=True,exist_ok=True)
    observer_lock=(folder/'observer.lock').open('a+b')
    if os.name=='nt':
        import msvcrt
        observer_lock.seek(0);observer_lock.write(b'0');observer_lock.flush();observer_lock.seek(0)
        msvcrt.locking(observer_lock.fileno(),msvcrt.LK_NBLCK,1)
    old=folder/'summary.json'
    if old.exists():
        previous=json.loads(old.read_text(encoding='utf-8'))
        if previous.get('status')=='running' and psutil.pid_exists(previous.get('watcher_pid',0)):
            raise RuntimeError('An observer is already running in this folder')
    proc=collector(args.port);previous_pid=proc.pid if proc else None
    started=time.time();origin=time.monotonic();deadline=origin+args.seconds;due=origin
    log=Path(args.log) if args.log else None
    log_cursor=0;log_inode=None;latencies=[];cpu=[];memory=[];errors=[];error_count=0;restarts=0;max_age=0;last_tick=origin;samples=0
    if log and log.exists():
        initial=log.stat();log_cursor=initial.st_size;log_inode=initial.st_ino
    def record(kind,detail,now):
        nonlocal error_count
        error_count+=1;item=dict(at=stamp(now),kind=kind,detail=str(detail)[:4000]);errors.append(item)
        if len(errors)>100:errors.pop(0)
        try:
            with (folder/'incidents.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps(item,ensure_ascii=False)+'\n')
        except OSError:item['incident_write_failed']=True
    while True:
        tick=time.time();clock=time.monotonic();point=dict(at=stamp(tick),elapsed_seconds=clock-origin);samples+=1
        if clock-last_tick>args.interval*1.5:
            record('observation_gap',f'{clock-last_tick:.2f} seconds between samples (sleep or watcher pause)',tick)
        last_tick=clock
        begin=time.perf_counter()
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(args.url+'/api/status',timeout=5) as r:data=json.load(r)
            elapsed=(time.perf_counter()-begin)*1000;latencies.append(elapsed)
            age=data.get('sample_age_seconds')
            if age is None and data.get('updated'):age=time.time()-data['updated']
            if age is not None:max_age=max(max_age,age)
            point.update(api_ms=elapsed,version=data.get('version'),channel=data.get('channel'),sample_age_seconds=age,jobs=len(data.get('jobs',[])),gpu_count=len(data.get('gpus',[])))
            if data.get('app_id')!='ai.gpu-monitor' or data.get('version')!=args.version or data.get('channel','')!=args.channel:record('wrong_application',str((data.get('version'),data.get('channel'))),tick)
            if age is None or not 0<=age<=15 or data.get('restored_session'):record('stale_data',age,tick)
            point['gpu_names']=[g.get('name') for g in data.get('gpus',[])]
            expected=getattr(args,'gpu',None)
            if expected and expected not in point['gpu_names']:record('gpu_missing',expected,tick)
            for key in ('error','gpu_error'):
                if data.get(key):record(key,data[key],tick)
        except Exception as e:record('api_unavailable',str(e),tick);point['api_error']=str(e)
        try:
            if not proc or not proc.is_running():
                proc=collector(args.port)
                if proc and previous_pid and proc.pid!=previous_pid:restarts+=1;record('collector_restart',f'{previous_pid} -> {proc.pid}',tick)
                if proc:previous_pid=proc.pid
            if proc:
                rss=proc.memory_info().rss;load=proc.cpu_percent()/max(1,psutil.cpu_count() or 1)
                cpu.append(load);memory.append(rss)
                point.update(collector_pid=proc.pid,cpu_percent_of_machine=load,rss_bytes=rss)
            else:record('collector_missing','Collector process not found',tick)
        except psutil.Error as e:record('process_observation',str(e),tick);proc=None
        try:
            st=log.stat() if log else None
            if st is None: raise FileNotFoundError('No log selected')
            if log_inode!=st.st_ino or st.st_size<log_cursor:log_cursor=0;log_inode=st.st_ino
            with log.open('rb') as f:
                f.seek(log_cursor);chunk=f.read(1024*1024);log_cursor=f.tell()
            if chunk:
                text=chunk.decode('utf-8',errors='replace')
                with (folder/'application-log.txt').open('a',encoding='utf-8') as f:f.write('\n['+stamp(tick)+']\n'+text)
                if 'ERROR' in text or 'Traceback' in text or 'CRITICAL' in text:record('application_log',text,tick)
                point['new_log_bytes']=len(chunk)
        except OSError as e:
            if log:record('log_read',str(e),tick)
        try:
            with (folder/'samples.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps(point,ensure_ascii=False)+'\n')
        except OSError as error:record('storage_error',str(error),tick)
        finished=clock>=deadline
        summary=dict(status='completed' if finished else 'running',watcher_pid=os.getpid(),started_at=stamp(started),expected_finish_at=stamp(tick+deadline-clock),
            last_sample_at=stamp(tick),elapsed_seconds=clock-origin,target_seconds=args.seconds,samples=samples,
            api_median_ms=statistics.median(latencies) if latencies else None,
            api_p95_ms=sorted(latencies)[min(len(latencies)-1,int(len(latencies)*.95))] if latencies else None,
            max_data_age_seconds=max_age,cpu_average_percent_of_machine=statistics.mean(cpu) if cpu else None,
            memory_first_bytes=memory[0] if memory else None,memory_current_bytes=memory[-1] if memory else None,
            memory_peak_bytes=max(memory) if memory else None,collector_restarts=restarts,error_count=error_count,recent_incidents=errors,
            passed=(error_count==0) if finished else None,application_log=str(log),last_point=point)
        try:atomic(folder/'summary.json',summary)
        except OSError as error:
            record('storage_error',str(error),tick)
            time.sleep(min(args.interval,5));continue
        if finished:observer_lock.close();return
        due=min(deadline,due+args.interval)
        if due < clock:
            record('missed_slot','Sample missed its scheduled interval',tick)
            due=min(deadline,clock+args.interval)
        time.sleep(max(0,due-time.monotonic()))

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--seconds',type=float,default=86400);p.add_argument('--interval',type=float,default=10);p.add_argument('--output',required=True)
    p.add_argument('--url',default='http://127.0.0.1:8790');p.add_argument('--version',default=VERSION);p.add_argument('--log')
    p.add_argument('--channel',default=CHANNEL)
    p.add_argument('--gpu',help='Require this exact GPU name in each status response')
    args=p.parse_args()
    if args.seconds<=0 or args.interval<=0:p.error('positive duration and interval required')
    args.port=urlsplit(args.url).port or 80
    run(args)
