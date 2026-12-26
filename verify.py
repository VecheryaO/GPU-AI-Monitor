"""Read-only runtime / soak verification: runtime/python.exe verify.py --seconds 86400."""
import argparse
import json
from pathlib import Path
import statistics
import time
import urllib.request

def run(args):
    started=time.time();latencies=[];errors=[];versions=set();last_updated=None;max_age=0;samples=0
    while time.time()-started<args.seconds:
        begin=time.perf_counter()
        try:
            with urllib.request.urlopen(args.url+'/api/status',timeout=5) as r:data=json.load(r)
            latencies.append((time.perf_counter()-begin)*1000)
            versions.add(data.get('version'));samples+=1
            if data.get('updated'):
                max_age=max(max_age,time.time()-data['updated']);last_updated=data['updated']
            if data.get('error'):errors.append({'at':time.time(),'error':data['error']})
        except Exception as e:errors.append({'at':time.time(),'error':str(e)})
        result=dict(duration_seconds=time.time()-started,samples=samples,versions=sorted(versions),
                    api_median_ms=statistics.median(latencies) if latencies else None,
                    api_p95_ms=sorted(latencies)[min(len(latencies)-1,int(len(latencies)*.95))] if latencies else None,
                    max_sample_age_seconds=max_age,last_updated=last_updated,errors=errors[-1000:])
        path=Path(args.output);path.parent.mkdir(parents=True,exist_ok=True)
        tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8');tmp.replace(path)
        remaining=args.seconds-(time.time()-started)
        if remaining>0:time.sleep(min(args.interval,remaining))
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0 if samples and not errors else 1

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--url',default='http://127.0.0.1:8790');p.add_argument('--seconds',type=float,default=60)
    p.add_argument('--interval',type=float,default=2);p.add_argument('--output',default='verification.json');a=p.parse_args()
    if a.seconds<=0 or a.interval<=0:p.error('Duration and interval must be positive')
    raise SystemExit(run(a))
