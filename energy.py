from pathlib import Path
import json
from datetime import datetime, timedelta, timezone

def read_json(path):
    try: return json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError): return None

class EnergyMeter:
    """Integrate measured watts. Never estimate across shutdowns or long gaps."""
    tz = timezone(timedelta(hours=3))

    def __init__(self, path):
        self.path=Path(path)
        saved=read_json(self.path) or {}
        self.days=saved.get('days',{})
        self.previous=None
        self.last_save=0

    def sample(self, now, watts):
        if watts is not None and self.previous:
            before,power=self.previous
            duration=now-before
            if 0 < duration <= 30:
                cursor=before
                while cursor < now:
                    local=datetime.fromtimestamp(cursor,self.tz)
                    midnight=datetime.combine(local.date()+timedelta(days=1),datetime.min.time(),self.tz).timestamp()
                    end=min(now,midnight)
                    # Linear interpolation also splits midnight-spanning measurements.
                    a=power+(watts-power)*(cursor-before)/duration
                    b=power+(watts-power)*(end-before)/duration
                    key=local.date().isoformat()
                    day=self.days.setdefault(key,{'wh':0.0,'seconds':0.0,'first_sample':cursor})
                    day['wh']+=(a+b)/2*(end-cursor)/3600
                    day['seconds']+=end-cursor
                    day['last_sample']=end
                    cursor=end
        self.previous=(now,watts) if watts is not None else None
        if now-self.last_save>=30:
            self.save();self.last_save=now
        key=datetime.fromtimestamp(now,self.tz).date().isoformat()
        day=self.days.get(key,{})
        return {'date':key,'kwh':day.get('wh',0)/1000,'measured_seconds':day.get('seconds',0),'timezone':'Europe/Moscow','first_sample':day.get('first_sample')}

    def save(self):
        tmp=self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps({'days':self.days},ensure_ascii=False,indent=2),encoding='utf-8')
        tmp.replace(self.path)
