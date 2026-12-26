"""Local Bionic cancellation protocol v1, shared by collector and dispatcher.

The per-job OS lock covers the final reread and upstream submission. A waiting
job is only cancelled while holding that same lock; a stale in-memory record
can therefore never submit it afterwards. No global ComfyUI interrupt is used.
"""
import contextlib
import json
import os
from pathlib import Path
import re
import time
import threading
import sys

PROTOCOL = 1
_THREAD_LOCKS = [threading.Lock() for _ in range(64)]


def write_json(path, data):
    path = Path(path)
    temporary = path.with_name(path.name + '.' + str(os.getpid()) + '.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    for attempt in range(10):
        try:
            temporary.replace(path)
            break
        except PermissionError:
            if attempt == 9: raise
            time.sleep(.05)


def job_path(root, job_id):
    if not isinstance(job_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', job_id):
        raise ValueError('Некорректный job_id CUDA FIFO')
    directory = (Path(root) / 'jobs').resolve()
    target = directory / (job_id + '.json')
    if target.resolve().parent != directory:
        raise ValueError('Задание находится вне каталога очереди')
    return target


@contextlib.contextmanager
def job_lock(path, timeout=2):
    # Windows byte-range locks are per process; also serialize local threads.
    local=_THREAD_LOCKS[hash(os.path.normcase(str(Path(path).resolve()))) % len(_THREAD_LOCKS)]
    if not local.acquire(timeout=timeout):
        raise TimeoutError('Задача уже изменяется. Дождитесь обновления очереди')
    try:
        with _os_job_lock(path,timeout): yield
    finally: local.release()


@contextlib.contextmanager
def _os_job_lock(path, timeout):
    lock_path = Path(path).with_suffix('.control-lock')
    with lock_path.open('a+b') as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b'0'); stream.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                stream.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError('Диспетчер передаёт задачу. Дождитесь обновления очереди')
                time.sleep(.05)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def heartbeat(root, revision=1):
    write_json(Path(root) / 'monitor-control.json',
               dict(protocol=PROTOCOL, revision=revision,pid=os.getpid(), updated=time.time(),
                    launcher=dict(python=sys.executable,environment={k:os.environ[k] for k in ('CUDA_VISIBLE_DEVICES','CUDA_DEVICE_ORDER') if k in os.environ})))


def available(root, now=None):
    try:
        data = json.loads((Path(root) / 'monitor-control.json').read_text(encoding='utf-8'))
        age = (time.time() if now is None else now) - float(data['updated'])
        import psutil
        return data.get('protocol') == PROTOCOL and 0 <= age < 30 and psutil.pid_exists(int(data['pid']))
    except (OSError, ValueError, TypeError, KeyError):
        return False


def cancel_waiting(root, job_id):
    if not available(root):
        raise ValueError('Диспетчер CUDA FIFO не поддерживает отмену или не отвечает. Требуется протокол v1')
    path = job_path(root, job_id)
    with job_lock(path):
        record = json.loads(path.read_text(encoding='utf-8'))
        if record.get('job_id') != job_id:
            raise ValueError('job_id файла не совпадает с выбранной задачей')
        if record.get('upstream_id'):
            return record
        if record.get('dispatch_status') != 'waiting':
            raise ValueError('Задача уже передаётся исполнителю или завершена. Обновите очередь')
        record.update(dispatch_status='cancelled', finished_at=time.time(),
                      cancel_requested_at=time.time(), cancel_source='gpu-monitor', error='')
        write_json(path, record)
        return record
