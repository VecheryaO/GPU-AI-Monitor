"""Durable daily energy checkpoints, deduplicated across sessions and restarts."""
import bisect
import calendar
from datetime import datetime,timedelta
import json
import math
import time
from energy import EnergyMeter


def number(value):
    return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value) and value>=0


def checkpoint(day,row,observed=None):
    try:
        start=datetime.strptime(day,'%Y-%m-%d').replace(tzinfo=EnergyMeter.tz).timestamp()
        end=start+86400
    except (ValueError,TypeError):return None
    if not isinstance(row,dict) or not number(row.get('wh')) or not number(row.get('seconds')):return None
    first=row.get('first_sample')
    if not number(first):first=start
    if not start<=first<end:return None
    last=row.get('last_sample');known=number(last) and first<=last<=end
    if not known and number(observed) and first<=observed<end:last=observed;known=True
    if not known:last=end
    return dict(wh=row['wh'],seconds=min(86400,row['seconds']),first_sample=first,last_sample=last,end_known=known)


class EnergyHistory:
    def __init__(self,db):
        self.db=db
        self.db.execute('CREATE TABLE IF NOT EXISTS energy_checkpoints(day TEXT, origin TEXT, data TEXT, PRIMARY KEY(day,origin))')
        self.db.commit()

    def merge(self,days,observed=None,commit=True):
        if not isinstance(days,dict):return
        for day,value in days.items():
            row=checkpoint(day,value,observed)
            if row is None:continue
            origin=f"{row['first_sample']:.6f}"
            old=self.db.execute('SELECT data FROM energy_checkpoints WHERE day=? AND origin=?',(day,origin)).fetchone()
            if old:
                previous=json.loads(old[0])
                if previous['wh']>row['wh'] or (previous['wh']==row['wh'] and previous['end_known'] and not row['end_known']):
                    row=dict(previous,seconds=max(previous['seconds'],row['seconds']))
                else:
                    row['seconds']=max(previous['seconds'],row['seconds'])
            self.db.execute('INSERT OR REPLACE INTO energy_checkpoints VALUES(?,?,?)',(day,origin,json.dumps(row)))
        if commit:self.db.commit()

    def restore_sessions(self):
        for raw,updated in self.db.execute("SELECT json_extract(data,'$.energy'),json_extract(data,'$.updated') FROM sessions WHERE data IS NOT NULL"):
            if not raw:continue
            energy=json.loads(raw)
            if not isinstance(energy,dict) or not isinstance(energy.get('date'),str) or not number(energy.get('kwh')):continue
            self.merge({energy['date']:dict(wh=energy['kwh']*1000,seconds=energy.get('measured_seconds'),first_sample=energy.get('first_sample'))},updated,commit=False)
        self.db.commit()

    def days(self):
        groups={}
        for day,raw in self.db.execute('SELECT day,data FROM energy_checkpoints ORDER BY day'):
            groups.setdefault(day,[]).append(json.loads(raw))
        result={}
        for day,rows in groups.items():
            # Choose the largest non-overlapping measured total. Unknown end times
            # occupy the remainder of the day: overlapping archives are never added.
            rows.sort(key=lambda r:r['last_sample']);ends=[r['last_sample'] for r in rows]
            best=[(0.,0.,[])]
            for i,row in enumerate(rows):
                prior=bisect.bisect_right(ends,row['first_sample'],0,i)
                take=(best[prior][0]+row['wh'],best[prior][1]+row['seconds'],best[prior][2]+[i])
                best.append(take if take[:2]>best[-1][:2] else best[-1])
            selected=[rows[i] for i in best[-1][2]]
            result[day]=dict(wh=sum(r['wh'] for r in selected),seconds=min(86400,sum(r['seconds'] for r in selected)),
                             first_sample=min((r['first_sample'] for r in selected),default=None),
                             last_sample=max((r['last_sample'] for r in selected),default=None),
                             overlapping_archives=len(selected)<len(rows))
        return result

    def month(self,month,tariff,currency,now=None):
        now=time.time() if now is None else now
        if not month:month=datetime.fromtimestamp(now,EnergyMeter.tz).strftime('%Y-%m')
        if not isinstance(month,str) or len(month)!=7:raise ValueError('Месяц: ГГГГ-ММ')
        try:start=datetime.strptime(month,'%Y-%m').replace(tzinfo=EnergyMeter.tz)
        except ValueError:raise ValueError('Месяц: ГГГГ-ММ')
        if start.strftime('%Y-%m')!=month:raise ValueError('Месяц: ГГГГ-ММ')
        count=calendar.monthrange(start.year,start.month)[1];end=start+timedelta(days=count)
        cutoff=max(start.timestamp(),min(now,end.timestamp()));expected=cutoff-start.timestamp()
        days=self.days();items=[]
        for i in range(count):
            date=start+timedelta(days=i)
            if date.timestamp()>=cutoff:break
            key=date.date().isoformat();row=days.get(key,{});measured=min(row.get('seconds',0),cutoff-date.timestamp(),86400)
            kwh=row.get('wh',0)/1000 if measured>0 else None
            items.append(dict(date=key,kwh=kwh,cost=kwh*tariff if kwh is not None and tariff is not None else None,measured_seconds=measured,
                              overlapping_archives=row.get('overlapping_archives',False)))
        wh=sum((r['kwh'] or 0) for r in items);seconds=sum(r['measured_seconds'] for r in items)
        sessions=self.db.execute('SELECT COUNT(*) FROM sessions WHERE data IS NOT NULL AND started<? AND COALESCE(ended,saved)>?',(cutoff,start.timestamp())).fetchone()[0]
        return dict(month=month,start=start.timestamp(),end=cutoff,kwh=wh,cost=wh*tariff if tariff is not None else None,tariff=tariff,currency=currency,tariff_basis='current',
                    measured_seconds=seconds,expected_seconds=expected,coverage=min(1,seconds/expected) if expected else 0,
                    recorded_days=sum(r['kwh'] is not None for r in items),missing_days=sum(r['kwh'] is None for r in items),
                    first_recorded_day=next((r['date'] for r in items if r['kwh'] is not None),None),sessions=sessions,days=items,
                    partial=seconds+1<expected,overlapping_archives=any(r['overlapping_archives'] for r in items))
