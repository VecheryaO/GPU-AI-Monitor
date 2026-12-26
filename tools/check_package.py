"""Verify release artifacts without touching the user's profile."""
import hashlib
import json
from pathlib import Path
import sys
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from version import VERSION,CHANNEL


def check(condition,message):
    if not condition:
        raise ValueError(message)


def main():
    dist=ROOT/'dist'
    stem='GPU-Monitor-AI-'+VERSION+('-'+CHANNEL if CHANNEL else '')
    prefix='GPU-Monitor-AI-'+'.'.join(VERSION.split('.')[:2])+'/'
    exe=dist/(stem+'.exe')
    archive=dist/(stem+'-win-x64.zip')
    sums=''.join(hashlib.sha256(f.read_bytes()).hexdigest()+'  '+f.name+'\n' for f in (exe,archive))
    check(sums==(dist/'SHA256SUMS.txt').read_text(encoding='ascii'),'Checksum mismatch')
    check(archive.read_bytes() in exe.read_bytes(),'EXE contains a different payload')
    with zipfile.ZipFile(archive) as z:
        names=z.namelist()
        check(len(names)==len(set(n.casefold() for n in names)),'Duplicate ZIP member')
        check(all(n.startswith(prefix) and '\\' not in n and ':' not in n and '..' not in n.split('/') for n in names),'Invalid archive path')
        manifest=json.loads(z.read(prefix+'manifest.json'))
        check((manifest['version'],manifest['channel'])==(VERSION,CHANNEL),'Wrong release channel')
        members=manifest['files']
        check({n[len(prefix):] for n in names}==set(members)|{'manifest.json'},'Unexpected payload')
        required={'LICENSE','THIRD_PARTY.md','desktop/GPU-Monitor.exe','desktop/WebView2-LICENSE.txt','desktop/WebView2-NOTICE.txt',
                  'runtime/LICENSE.txt','runtime/pythonw.exe','runtime/python313.zip','service.py',
                  'version.py','app.html','assets/app.js','assets/app.css','nvidia_overlay.py','PRIVACY.md'}
        check(required<=set(members),'Missing components')
        for name,expected in members.items():
            data=z.read(prefix+name)
            check(hashlib.sha256(data).hexdigest()==expected,'Hash mismatch: '+name)
            if (ROOT/name).is_file() and not name.startswith(('desktop/','runtime/')):
                check(data==(ROOT/name).read_bytes(),'Source mismatch: '+name)
            path=Path(name)
            check(path.suffix.lower() not in ('.sqlite3','.db','.json','.jsonl','.log','.pyc','.env','.pfx','.pem','.lnk'),'Unexpected data: '+name)
            check(not name.startswith(('qa-','tests/','.git/')),'Private file: '+name)
            if path.suffix.lower() in ('.py','.md','.cs','.js','.html','.cmd','.css'):
                lower=data.lower().replace(b'\\',b'/')
                check(b':/users/' not in lower and b'file:///' not in lower,'Local path: '+name)
        for dep in manifest['dependencies']:
            check(any(n.lower().startswith('runtime/lib/site-packages/'+dep.lower()+'-') and '/license' in n.lower() for n in members),'No license for '+dep)
        print('Verified',len(members),'files,',len(manifest['dependencies']),'dependencies and embedded ZIP')


if __name__=='__main__':
    main()
