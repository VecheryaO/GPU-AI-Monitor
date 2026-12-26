"""Reproducible offline Windows package using an existing embeddable Python.

Usage: python build.py --python-root PATH_TO_EMBEDDABLE_PYTHON
Only the declared runtime distributions and their active dependencies are copied.
"""
import argparse
import hashlib
import importlib.metadata as metadata
import json
from pathlib import Path
import shutil
import subprocess
import sys
import stat
import time
import zipfile
import tempfile
from packaging.requirements import Requirement

ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT))

def copy_file(source,target):
    target=Path(target)
    if target.exists():
        if target.read_bytes()==Path(source).read_bytes(): return str(target)
        target.chmod(stat.S_IWRITE|stat.S_IREAD)
    return shutil.copyfile(source,target)

def build(python_root):
    from version import VERSION as version, CHANNEL
    series='.'.join(version.split('.')[:2])
    sources=ROOT/'dist'/'generated'; sources.mkdir(parents=True,exist_ok=True)
    for source_name in ('AppV1.cs','Bootstrap.cs','app.manifest'):
        text=(ROOT/'desktop'/source_name).read_text(encoding='utf-8')
        (sources/source_name).write_text(text.replace('@APP_RELEASE@',version+('-'+CHANNEL if CHANNEL else '')).replace('@APP_VERSION@',version).replace('@APP_SERIES@',series).replace('@APP_LABEL@',series+(' RC'+CHANNEL[3:] if CHANNEL.startswith('rc.') else '')).replace('@APP_CHANNEL@',CHANNEL),encoding='utf-8')
    sys.path.insert(0,str(ROOT))
    from icon import make_icon
    app_icon=make_icon()
    source=Path(python_root).resolve()
    # A previous unpacked app may contain user settings or files added after build.
    work=tempfile.TemporaryDirectory(dir=ROOT/'dist',prefix='build-')
    target=Path(work.name)/('GPU-Monitor-AI-'+series)
    target.mkdir()
    artifact='GPU-Monitor-AI-'+version+('-'+CHANNEL if CHANNEL else '')
    runtime=target/'runtime'; runtime.mkdir(exist_ok=True)
    for name in ['LICENSE.txt', '_asyncio.pyd', '_bz2.pyd', '_ctypes.pyd', '_decimal.pyd', '_elementtree.pyd', '_hashlib.pyd', '_lzma.pyd', '_multiprocessing.pyd', '_overlapped.pyd', '_queue.pyd', '_socket.pyd', '_sqlite3.pyd', '_ssl.pyd', '_uuid.pyd', '_wmi.pyd', '_zoneinfo.pyd', 'libcrypto-3.dll', 'libffi-8.dll', 'libssl-3.dll', 'pyexpat.pyd', 'python.exe', 'python3.dll', 'python313.dll', 'python313.zip', 'pythonw.exe', 'select.pyd', 'sqlite3.dll', 'unicodedata.pyd', 'vcruntime140.dll', 'vcruntime140_1.dll', 'winsound.pyd']:
        copy_file(source/name,runtime/name)
    if not (runtime/'python313.zip').exists(): raise RuntimeError('Required: Python 3.13 embeddable distribution')
    (runtime/'python313._pth').write_text('python313.zip\n.\n..\nLib/site-packages\nimport site\n',encoding='utf-8')
    site=runtime/'Lib'/'site-packages'; site.mkdir(parents=True,exist_ok=True)
    versions={}; pending=['aiohttp','psutil']
    while pending:
        name=pending.pop()
        dist=metadata.distribution(name); canonical=dist.metadata['Name'].lower()
        if canonical in versions: continue
        versions[canonical]=dist.version
        for dep in dist.requires or []:
            req=Requirement(dep)
            if req.marker is None or req.marker.evaluate({'extra':''}): pending.append(req.name)
        origin=Path(dist.locate_file('')).resolve()
        for item in dist.files or []:
            old=Path(dist.locate_file(item)).resolve()
            if not old.is_relative_to(origin) or not old.is_file(): continue
            if old.name in ('direct_url.json','REQUESTED','INSTALLER','RECORD') or old.suffix=='.pyc':continue
            new=site/old.relative_to(origin); new.parent.mkdir(parents=True,exist_ok=True); copy_file(old,new)
    desktop=target/'desktop'; desktop.mkdir(exist_ok=True)
    for name in ('Microsoft.Web.WebView2.Core.dll','Microsoft.Web.WebView2.WinForms.dll','WebView2Loader.dll'):
        copy_file(ROOT/'desktop'/name,desktop/name)
    for name in ('LICENSE.txt','NOTICE.txt'):
        copy_file(ROOT/'desktop'/'sdk'/'package'/name,desktop/('WebView2-'+name))
    files=(
        'service.py','monitor.py','storage.py','energy.py','energy_history.py','process_memory.py',
        'bionic_control.py','executor_control.py','desktop_gpu.py','windows_work.py','nvidia_overlay.py',
        'gpu_preferences.py','queue_jobs.py','job_control.py','ai_processes.py','data_paths.py','version.py',
        'app.html','README.md','docs/overview.png','CHANGELOG.md','RELEASE-1.3.md','THIRD_PARTY.md','PRIVACY.md',
        'assets/app.js','assets/app.css','assets/app-icon.svg','integrations/gpu_monitor_bridge.py',
        'integrations/bionic/install.py','integrations/bionic/bionic_control.py','integrations/bionic/fifo_process.py',
    )
    for name in files:
        (target/name).parent.mkdir(parents=True,exist_ok=True)
        copy_file(ROOT/name,target/name)
    if (ROOT/'LICENSE').exists():copy_file(ROOT/'LICENSE',target/'LICENSE')
    compiler=Path('C:/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe')
    references=['System.dll','System.Core.dll','System.Drawing.dll','System.Windows.Forms.dll','System.Web.Extensions.dll','System.IO.Compression.dll',
                str(desktop/'Microsoft.Web.WebView2.Core.dll'),str(desktop/'Microsoft.Web.WebView2.WinForms.dll')]
    cmd=[str(compiler),'/nologo','/target:winexe','/platform:x64','/optimize+','/win32icon:'+str(app_icon),
         '/win32manifest:'+str(sources/'app.manifest'),'/out:'+str(desktop/'GPU-Monitor-next.exe')]
    cmd.extend('/reference:'+r for r in references); cmd.append(str(sources/'AppV1.cs'))
    subprocess.run(cmd,check=True)
    for attempt in range(15):
        try:
            (desktop/'GPU-Monitor-next.exe').replace(desktop/'GPU-Monitor.exe');break
        except PermissionError:
            if attempt==14:raise
            time.sleep(1)
    (target/'Start GPU Monitor AI.cmd').write_text('@echo off\r\nstart "" "%~dp0desktop\\GPU-Monitor.exe"\r\n',encoding='ascii')
    manifest={'version':version,'channel':CHANNEL,'python':sys.version,'dependencies':dict(sorted(versions.items())),'files':{}}
    def ship(p):
        return p.is_file() and '__pycache__' not in p.parts and p.suffix not in ('.pyc','.log') and p.name not in ('daily-energy.json','local-settings.json','smoke-result.json')
    for p in sorted(target.rglob('*')):
        if ship(p) and p.name!='manifest.json': manifest['files'][p.relative_to(target).as_posix()]=hashlib.sha256(p.read_bytes()).hexdigest()
    for relative in manifest['files']:
        if relative.endswith('.py'):
            compile((target/relative).read_text(encoding='utf-8-sig'),relative,'exec')
    (target/'manifest.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8')
    archive=ROOT/'dist'/(artifact+'-win-x64.zip')
    with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED,compresslevel=6) as z:
        for p in sorted(target.rglob('*')):
            if ship(p): z.write(p,Path('GPU-Monitor-AI-'+series)/p.relative_to(target))
    single=ROOT/'dist'/(artifact+'.exe')
    staging=single.with_name(single.stem+'-next.exe')
    subprocess.run([str(compiler),'/nologo','/target:winexe','/platform:x64','/optimize+','/win32icon:'+str(app_icon),
        '/win32manifest:'+str(sources/'app.manifest'),'/out:'+str(staging),
        '/reference:System.dll','/reference:System.Core.dll','/reference:System.Windows.Forms.dll',
        '/reference:System.IO.Compression.dll','/reference:System.IO.Compression.FileSystem.dll',
        '/resource:'+str(archive)+',GPU.Monitor.Payload',str(sources/'Bootstrap.cs')],check=True)
    for attempt in range(15):
        try: staging.replace(single);break
        except PermissionError:
            if attempt==14:raise
            time.sleep(1)
    sums=''.join(hashlib.sha256(file.read_bytes()).hexdigest()+'  '+file.name+'\n' for file in (single,archive))
    (ROOT/'dist'/'SHA256SUMS.txt').write_text(sums,encoding='ascii',newline='\n')
    work.cleanup()
    print(json.dumps({'archive':str(archive),'exe':str(single),'dependencies':versions,'bytes':single.stat().st_size},ensure_ascii=False,indent=2))

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--python-root',required=True);args=parser.parse_args();build(args.python_root)
