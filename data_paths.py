"""One user-owned data location shared by packaged and ordinary Windows launches."""
import os
from pathlib import Path
import shutil
import sqlite3
import uuid


def default_data_dir():return Path.home()/'.gpu-monitor'/'Data'


def migrate_legacy(source,target):
    source=Path(source);target=Path(target)
    if (target/'monitor.sqlite3').exists() or not (source/'monitor.sqlite3').exists():return False
    target.mkdir(parents=True,exist_ok=True)
    temp=target/('migration-'+uuid.uuid4().hex+'.tmp')
    try:
        old=sqlite3.connect((source/'monitor.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)
        new=sqlite3.connect(temp)
        try:
            old.backup(new);new.execute('PRAGMA journal_mode=DELETE')
            if new.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise ValueError('Резервная копия истории не прошла проверку')
        finally:new.close();old.close()
        for path in source.glob('*.json'):
            if not (target/path.name).exists():shutil.copy2(path,target/path.name)
        temp.replace(target/'monitor.sqlite3')
        return True
    finally:
        if temp.exists():temp.unlink()
