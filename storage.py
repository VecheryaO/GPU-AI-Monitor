"""Local durable telemetry, task history and conservative predictions."""
import csv
import asyncio
import hashlib
import io
import json
import sqlite3
import statistics
import time
import tempfile
import uuid
from pathlib import Path


def signature(graph):
    if not isinstance(graph, dict):
        return None
    excluded = {'seed', 'noise_seed', 'filename_prefix', 'text', 'prompt', 'tags'}
    reduced = {}
    for key, node in graph.items():
        if isinstance(node, dict):
            reduced[key] = {'class_type': node.get('class_type'), 'inputs': {
                k: v for k, v in node.get('inputs', {}).items() if k not in excluded}}
    return hashlib.sha256(json.dumps(reduced, sort_keys=True).encode()).hexdigest() if reduced else None


class Store:
    def __init__(self, path, *, worker=False):
        self.path=Path(path)
        if worker:
            # Open only an already initialized database. Never migrate it or
            # checkpoint another connection's WAL when a worker exits.
            self.db=sqlite3.connect(self.path.resolve().as_uri()+'?mode=rw',uri=True,timeout=3)
            return
        self.db = sqlite3.connect(path)
        if self.db.execute('PRAGMA user_version').fetchone()[0]>1:
            self.db.close()
            raise RuntimeError('База создана более новой версией GPU Monitor')
        existing=self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        if existing and (('actions',) not in existing or ('job_payloads',) not in existing):
            folder=self.path.parent/'backups'; folder.mkdir(exist_ok=True)
            target=folder/('before-1.3-'+str(time.time_ns())+'.sqlite3')
            backup=sqlite3.connect(target)
            try:
                self.db.backup(backup)
                if backup.execute('PRAGMA quick_check').fetchone()[0]!='ok':
                    raise RuntimeError('Не удалось проверить резервную копию перед обновлением')
            finally: backup.close()
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA busy_timeout=3000')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS samples(ts REAL, gpu TEXT, data TEXT, PRIMARY KEY(ts,gpu));
        CREATE TABLE IF NOT EXISTS minutes(bucket INTEGER, gpu TEXT, data TEXT, PRIMARY KEY(bucket,gpu));
        CREATE TABLE IF NOT EXISTS jobs(key TEXT PRIMARY KEY, finished REAL, status TEXT, signature TEXT, data TEXT);
        CREATE INDEX IF NOT EXISTS jobs_finished ON jobs(finished);
        CREATE INDEX IF NOT EXISTS jobs_signature ON jobs(signature,status);
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, message TEXT, key TEXT);
        CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, started REAL, saved REAL, ended REAL, data TEXT);
        CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY, key TEXT, requested REAL, updated REAL, state TEXT, data TEXT);
        CREATE INDEX IF NOT EXISTS actions_key ON actions(key,requested);
        CREATE TABLE IF NOT EXISTS job_payloads(key TEXT PRIMARY KEY, data TEXT);
        PRAGMA user_version=1;
        ''')
        self.last_prune = 0

    async def offload(self, operation, *args, write=False, **kwargs):
        def run():
            other=Store(self.path,worker=True)
            try:
                if not write:
                    # A graph reads minutes and raw samples in two queries.
                    # Both must see the same snapshot during compaction.
                    other.db.execute('PRAGMA query_only=ON')
                    other.db.execute('BEGIN')
                return operation(other,*args,**kwargs)
            finally:
                other.db.close()
        return await asyncio.to_thread(run)

    def begin_session(self):
        key = uuid.uuid4().hex
        self.db.execute('INSERT INTO sessions VALUES(?,?,NULL,NULL,NULL)', (key, time.time()))
        self.db.commit()
        return key

    def save_session(self, key, snapshot, ended=False):
        if not snapshot.get('updated') or snapshot.get('restored_session'):
            return
        now = time.time()
        self.db.execute('UPDATE sessions SET saved=?,ended=?,data=? WHERE id=?',
                        (now, now if ended else None, json.dumps(snapshot), key))
        self.db.commit()

    def sessions(self):
        return [dict(id=key, started=start, saved=saved, ended=end, updated=updated)
                for key,start,saved,end,updated in self.db.execute(
                    "SELECT id,started,saved,ended,json_extract(data,'$.updated') FROM sessions WHERE data IS NOT NULL ORDER BY started DESC")]

    def session(self, key=None):
        row = self.db.execute('SELECT id,started,saved,ended,data FROM sessions WHERE data IS NOT NULL '+
                              ('AND id=?' if key else 'ORDER BY started DESC LIMIT 1'), (key,) if key else ()).fetchone()
        if not row:
            return None
        uid,start,saved,end,raw = row
        return dict(id=uid, started=start, saved=saved, ended=end, snapshot=json.loads(raw))

    def sample(self, ts, gpus):
        for g in gpus:
            self.db.execute('INSERT OR REPLACE INTO samples VALUES(?,?,?)', (ts, g['uuid'], json.dumps(g)))
        self.db.commit()

    async def maintain(self, ts):
        if ts - self.last_prune > 3600:
            await self.offload(Store.prune,ts,write=True)
            self.last_prune = ts

    def prune(self, now):
        cutoff = now - 7 * 86400
        # Compact one elapsed day per pass to keep the polling loop responsive.
        first = self.db.execute('SELECT MIN(ts) FROM samples WHERE ts<?', (cutoff,)).fetchone()[0]
        if first is not None:
            end = int(min(cutoff, first + 86400)//60)*60
            # Compact complete minutes in small transactions. A cancelled run
            # leaves all unprocessed samples available for the next pass.
            start=int(first//60)*60
            while start<end:
                stop=min(start+1800,end)
                buckets={}
                for ts,gpu,data in self.db.execute('SELECT ts,gpu,data FROM samples WHERE ts>=? AND ts<? ORDER BY ts',(start,stop)):
                    buckets.setdefault((int(ts//60)*60,gpu),[]).append(json.loads(data))
                batch=[]
                for (bucket,gpu),rows in buckets.items():
                    avg={'uuid':gpu,'name':rows[-1].get('name'),'aggregate':True}
                    for field in ('load','memory_used','memory_total','temperature','power','cpu','ram_percent'):
                        vals=[r[field] for r in rows if isinstance(r.get(field),(int,float))]
                        avg[field]=statistics.mean(vals) if vals else None
                    batch.append((bucket,gpu,json.dumps(avg)))
                if batch:
                    with self.db:
                        self.db.executemany('INSERT OR REPLACE INTO minutes VALUES(?,?,?)',batch)
                        self.db.execute('DELETE FROM samples WHERE ts>=? AND ts<?',(start,stop))
                start=stop
        self.db.execute('DELETE FROM minutes WHERE bucket<?', (now - 90 * 86400,))
        self.db.execute('DELETE FROM events WHERE ts<?', (now - 90 * 86400,))
        self.db.commit()

    def points(self, start, end, gpu=None, limit=900):
        # One point per time bucket per device; never discard other GPUs via a global stride.
        step = max(1, (end - start) / limit)
        selected = {}
        for table, col in (('minutes', 'bucket'), ('samples', 'ts')):
            sql = f'SELECT {col},gpu,data FROM {table} WHERE {col}>=? AND {col}<=?'
            args = [start, end]
            if gpu:
                sql += ' AND gpu=?'; args.append(gpu)
            for ts, uid, raw in self.db.execute(sql + f' ORDER BY {col}', args):
                selected[(int((ts - start) / step), uid)] = dict(json.loads(raw), ts=ts)
        return sorted(selected.values(), key=lambda x: x['ts'])

    def event(self, kind, message, key=''):
        self.db.execute('INSERT INTO events(ts,kind,message,key) VALUES(?,?,?,?)', (time.time(), kind, message, key))
        self.db.commit()

    def action(self, row, state='sending', message='', action_id=None):
        now=time.time()
        action_id=action_id or uuid.uuid4().hex
        previous=self.db.execute('SELECT data FROM actions WHERE id=?',(action_id,)).fetchone()
        data=json.loads(previous[0]) if previous else dict(id=action_id,key=row['key'],job_id=row.get('job_id') or row.get('id'),
            prompt_id=row.get('prompt_id'),port=row.get('port'),requested=now,operation='cancel')
        for field in ('prompt_id','port'):
            if row.get(field) is not None: data[field]=row[field]
        data.update(state=state,message=message,updated=now)
        self.db.execute('INSERT OR REPLACE INTO actions VALUES(?,?,?,?,?,?)',
            (action_id,data['key'],data['requested'],now,state,json.dumps(data)))
        self.db.commit()
        return data

    def actions(self, key=None):
        sql='SELECT data FROM actions'+(' WHERE key=?' if key is not None else '')+' ORDER BY requested DESC LIMIT 200'
        return [json.loads(raw) for (raw,) in self.db.execute(sql,(key,) if key is not None else ())]

    def events(self, after=0):
        return [dict(id=i, ts=t, kind=k, message=m, key=j) for i,t,k,m,j in self.db.execute(
            'SELECT id,ts,kind,message,key FROM events WHERE id>? ORDER BY id DESC LIMIT 200', (after,))]

    def job(self, row, notify=False):
        key = row['key']
        old = self.db.execute('SELECT data FROM jobs WHERE key=?', (key,)).fetchone()
        previous = json.loads(old[0]) if old else {}
        merged = dict(previous)
        merged.update({k:v for k,v in row.items() if v is not None or k in ('progress','eta')})
        if previous.get('status') in ('completed','error','cancelled') and merged.get('status') in ('waiting','starting','running'):
            for field in ('status','finished','duration_seconds','error','outputs'):
                if field in previous:merged[field]=previous[field]
        merged['job_id']=merged.get('job_id') or merged.get('id')
        if merged.get('status') in ('completed','error','cancelled'):
            merged['progress']=None;merged['eta']=None;merged['can_cancel']=False
        if previous.get('forecast'):
            merged['forecast']=previous['forecast']
        if merged.get('finished') and merged.get('forecast'):
            merged['forecast_error_seconds']=abs(merged['finished']-merged['forecast']['finish'])
        self.db.execute('INSERT OR REPLACE INTO jobs VALUES(?,?,?,?,?)',
                        (key, merged.get('finished'), merged['status'], merged.get('signature'), json.dumps(merged)))
        self.db.commit()
        terminal = merged['status'] in ('completed', 'error', 'cancelled')
        if notify and terminal and previous.get('status') in ('running','waiting','starting'):
            self.event('error' if merged['status']=='error' else 'task',
                       f"{merged.get('model','ComfyUI')}: " + {'completed':'готово','error':'ошибка','cancelled':'отменено'}[merged['status']], key)
        return merged

    def jobs(self, search='', status='', port='', start=0, end=1e15, limit=100, offset=0):
        clauses = ["COALESCE(finished,json_extract(data,'$.created'),0) BETWEEN ? AND ?"]
        args = [start, end]
        if status:
            clauses.append('status=?'); args.append(status)
        if port:
            clauses.append("CAST(json_extract(data,'$.port') AS TEXT)=?"); args.append(str(port))
        if search:
            clauses.append('data LIKE ?'); args.append('%'+search+'%')
        where = ' AND '.join(clauses)
        count = self.db.execute('SELECT COUNT(*) FROM jobs WHERE '+where, args).fetchone()[0]
        rows = self.db.execute('SELECT data FROM jobs WHERE '+where+' ORDER BY COALESCE(finished,0) DESC LIMIT ? OFFSET ?', args+[limit,offset])
        items=[json.loads(r[0]) for r in rows]
        for row in items: row.setdefault('job_id',row.get('id'))
        return {'total': count, 'items': items}

    def prediction(self, row, now):
        if not row.get('signature') or row.get('observed') or not row.get('started'):
            return None
        records = self.db.execute("SELECT data FROM jobs WHERE signature=? AND status='completed' ORDER BY finished DESC LIMIT 50", (row['signature'],))
        durations = []
        for (raw,) in records:
            r = json.loads(raw)
            if r.get('started') and r.get('finished') and not r.get('observed') and str(r.get('port')) == str(row.get('port')):
                duration = r['finished'] - r['started']
                if duration > 0: durations.append(duration)
        if len(durations) < 5:
            return None
        elapsed = now-row['started']
        values = sorted(durations)
        return dict(samples=len(values), low_seconds=max(0,values[int((len(values)-1)*.1)]-elapsed),
                    high_seconds=max(0,values[int((len(values)-1)*.9)]-elapsed),
                    median_seconds=max(0,statistics.median(values)-elapsed), estimated=True)

    def interval_energy(self, start, end):
        """Measured whole-board energy during an interval, not task-exclusive energy."""
        rows = self.db.execute('SELECT ts,gpu,data FROM samples WHERE ts>=? AND ts<=? ORDER BY ts', (start-30,end+30))
        previous = {}; wh=0.; coverage={}
        for ts, uid, raw in rows:
            power = json.loads(raw).get('power')
            if power is None:
                previous.pop(uid, None); continue
            if uid in previous:
                before, p = previous[uid]; dt=ts-before
                a=max(start,before); b=min(end,ts)
                if 0 < dt <= 30 and b>a:
                    pa=p+(power-p)*(a-before)/dt; pb=p+(power-p)*(b-before)/dt
                    wh+=(pa+pb)/2*(b-a)/3600
                    coverage[uid]=coverage.get(uid,0)+b-a
            previous[uid]=(ts,power)
        return dict(kwh=wh/1000, measured_seconds_by_gpu=coverage,
                    scope='all_gpus_during_interval', exclusive=False)

    def close(self):
        self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        self.db.close()

    def backup_bytes(self):
        # Copy through SQLite's backup API so WAL content becomes a standalone DB.
        with tempfile.NamedTemporaryFile(suffix='.sqlite3',dir=self.path.parent,delete=False) as file:
            target=Path(file.name)
        copy=sqlite3.connect(target)
        try:
            self.db.backup(copy)
            copy.execute('PRAGMA journal_mode=DELETE')
            copy.close()
            return target.read_bytes()
        finally:
            copy.close()
            target.unlink(missing_ok=True)


def csv_text(rows, fields):
    stream=io.StringIO(newline=''); stream.write('\ufeff')
    writer=csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore'); writer.writeheader()
    for r in rows:
        # Keep spreadsheet clients from interpreting untrusted task text as formulas.
        writer.writerow({k:("'"+v if isinstance(v,str) and v.startswith(('=','+','-','@','\t','\r')) else v) for k,v in r.items()})
    return stream.getvalue()
