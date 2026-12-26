"""Read-only everyday Windows process and I/O monitoring, CPU in machine %."""
import time
import psutil
from process_memory import can_query_memory


class WorkSampler:
    def __init__(self):self.previous={};self.last=None;self.io=None
    def sample(self):
        now=time.monotonic();elapsed=now-self.last if self.last is not None else None
        previous=self.previous;current={};rows=[];cores=max(1,psutil.cpu_count() or 1)
        for process in psutil.process_iter(['pid'],ad_value=None):
            try:
                pid=process.info['pid']
                if not pid or not can_query_memory(pid):continue
                info=process.as_dict(['pid','name','create_time','cpu_times','memory_info'],ad_value=None)
                times=info.get('cpu_times');memory=info.get('memory_info');created=info.get('create_time')
                key=(pid,created);cpu=times.user+times.system if times else None
                if cpu is not None:current[key]=cpu
                percent=max(0,min(100,100*(cpu-previous[key])/elapsed/cores)) if elapsed and cpu is not None and key in previous else None
                rows.append(dict(pid=pid,name=info.get('name') or 'Недоступно',created=created,cpu_percent=percent,
                    ram_bytes=memory.rss if memory else None,private_bytes=getattr(memory,'private',None) if memory else None))
            except (psutil.Error,OSError):continue
        network=psutil.net_io_counters();disk=psutil.disk_io_counters()
        counters=dict(net_sent=network.bytes_sent,net_recv=network.bytes_recv,disk_read=disk.read_bytes if disk else None,disk_write=disk.write_bytes if disk else None)
        rates={k:max(0,(value-self.io[k])/elapsed) if elapsed and self.io and self.io.get(k) is not None and value is not None else None for k,value in counters.items()}
        self.previous=current;self.last=now;self.io=counters
        volumes=[]
        for volume in psutil.disk_partitions(all=False):
            try:
                if 'cdrom' in volume.opts or not volume.fstype:continue
                usage=psutil.disk_usage(volume.mountpoint)
                volumes.append(dict(path=volume.mountpoint,total=usage.total,used=usage.used,free=usage.free,percent=usage.percent))
            except (OSError,psutil.Error):continue
        return dict(updated=time.time(),processes=sorted(rows,key=lambda r:r['cpu_percent'] or 0,reverse=True),rates=rates,
            volumes=volumes,scope='readable_processes',cpu_scope='percent_of_machine',note='Защищённые процессы без доступа к памяти не опрашиваются. CPU — доля общей мощности компьютера; первое измерение ожидает следующего отсчёта. Сеть и диск — суммарно по системе.')


def app_path(pid,created):
    process=psutil.Process(pid)
    if process.create_time()!=created:raise ValueError('PID уже принадлежит другому процессу. Обновите список')
    return process.exe()
