"""Reversible per-user graphics preference for explicitly selected desktop apps.

Windows may override this preference; it is not a physical display/MUX switch.
No system GPU, CUDA executable or driver setting is changed.
"""
import json
import os
from pathlib import Path
import re
import time
import psutil
import ctypes as c
from ctypes import wintypes as w
from bionic_control import write_json
from windows_work import app_path
from process_memory import can_query_memory

KEY=r'Software\Microsoft\DirectX\UserGpuPreferences'
SAFE_APPS={'chrome.exe','msedge.exe','firefox.exe','brave.exe','opera.exe','vivaldi.exe',
    'notepad.exe','notepad++.exe','code.exe','winword.exe','excel.exe','powerpnt.exe','discord.exe','telegram.exe','vlc.exe'}
COMPUTE={'python.exe','pythonw.exe','comfyui.exe','ollama.exe','llama-server.exe','llama-cli.exe','nvidia-smi.exe','gpu-monitor.exe','msedgewebview2.exe'}


def visible_pids():
    if os.name!='nt':return set()
    api=c.WinDLL('user32');result=set()
    callback=c.WINFUNCTYPE(w.BOOL,w.HWND,w.LPARAM)
    api.EnumWindows.argtypes=[callback,w.LPARAM];api.EnumWindows.restype=w.BOOL
    api.IsWindowVisible.argtypes=[w.HWND];api.GetWindowTextLengthW.argtypes=[w.HWND]
    api.GetWindowThreadProcessId.argtypes=[w.HWND,c.POINTER(w.DWORD)]
    @callback
    def visit(hwnd,param):
        if api.IsWindowVisible(hwnd) and api.GetWindowTextLengthW(hwnd)>0:
            pid=w.DWORD();api.GetWindowThreadProcessId(hwnd,c.byref(pid));result.add(pid.value)
        return True
    api.EnumWindows(visit,0)
    return result


def eligible(path,pid,visible):
    name=Path(path).name.lower()
    if name in COMPUTE or name.startswith(('nvidia','nvcontainer','amd')):return False
    if name in SAFE_APPS:return True
    windows=Path(os.environ.get('WINDIR','C:/Windows')).resolve()
    return Path(path).suffix.lower()=='.exe' and not Path(path).resolve().is_relative_to(windows) and pid in visible


def power_saving(value,preference=1):
    if value is None:value=''
    if not isinstance(value,str):raise ValueError('Неизвестный формат предпочтений Windows')
    parts=[p for p in value.split(';') if p and p.split('=',1)[0].lower()!='gpupreference']
    if preference not in (0,1,2):raise ValueError('Неизвестное предпочтение GPU')
    return ';'.join(parts+['GpuPreference='+str(preference)])+';'


def candidates(memory=None,adapters=None):
    rows={};visible=visible_pids();memory=memory or {};samples={r['pid']:r for r in memory.get('items',[])}
    discrete={str(a['luid']) for a in (adapters or []) if not a['integrated']}
    for process in psutil.process_iter(['pid'],ad_value=None):
        try:
            if not can_query_memory(process.info['pid']):continue
            info=process.as_dict(['pid','name','create_time'],ad_value=None)
            path=process.exe();normalized=os.path.normcase(path)
            sample=samples.get(info['pid'],{})
            if sample.get('created') is not None and sample['created']!=info['create_time']:sample={}
            row=rows.setdefault(normalized,dict(pid=info['pid'],created=info['create_time'],name=info['name'],path=path,pids=[],ram_bytes=0,dgpu_bytes=0,gpu_bytes=0,ram_known=False,dgpu_known=False,gpu_known=False,eligible=False))
            row['eligible']=row['eligible'] or eligible(path,info['pid'],visible)
            row['pids'].append(info['pid'])
            if info['pid'] in visible:row.update(pid=info['pid'],created=info['create_time'])
            if sample.get('ram_bytes') is not None:row['ram_bytes']+=sample['ram_bytes'];row['ram_known']=True
            if sample.get('gpu_dedicated_bytes') is not None:row['gpu_bytes']+=sample['gpu_dedicated_bytes'];row['gpu_known']=True
            mapped=sample.get('gpu_by_adapter',{})
            if mapped and discrete:
                row['dgpu_bytes']+=sum(mapped.get(uid,{}).get('gpu_dedicated_bytes',0) for uid in discrete);row['dgpu_known']=True
            elif sample.get('gpu_dedicated_bytes')==0 and discrete:row['dgpu_known']=True
        except (psutil.Error,OSError):continue
    for row in rows.values():
        for field,known in [('ram_bytes','ram_known'),('gpu_bytes','gpu_known'),('dgpu_bytes','dgpu_known')]:
            if not row[known]:row[field]=None
        row['process_count']=len(row['pids'])
    return sorted((r for r in rows.values() if r['eligible']),key=lambda r:((r['dgpu_bytes'] or 0),(r['gpu_bytes'] or 0),(r['ram_bytes'] or 0)),reverse=True)


MODES={'system':0,'power_saving':1,'high_performance':2}


class Preferences:
    def __init__(self,data_dir):self.path=Path(data_dir)/'igpu-preferences-backup.json'
    def backup(self):
        try:backup=json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:backup={'values':{}}
        if not isinstance(backup,dict) or not isinstance(backup.get('values'),dict):raise ValueError('Резервная копия предпочтений повреждена; изменения не применены')
        return backup
    def describe(self,rows):
        import winreg
        result=[dict(row) for row in rows];known={os.path.normcase(row['path']) for row in rows}
        for path in self.backup()['values']:
            if os.path.normcase(path) not in known and eligible(path,0,{0}):
                result.append(dict(pid=None,created=None,name=Path(path).name,path=path,pids=[],process_count=0,ram_bytes=None,gpu_bytes=None,dgpu_bytes=None))
        for row in result:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER,KEY,0,winreg.KEY_READ) as key:value,kind=winreg.QueryValueEx(key,row['path'])
                match=re.search(r'(?:^|;)GpuPreference=(\d+)(?:;|$)',value) if kind==winreg.REG_SZ else None
                row['preference']=next((mode for mode,number in MODES.items() if match and number==int(match[1])),'system' if kind==winreg.REG_SZ and not match else None)
            except FileNotFoundError:row['preference']='system'
            except OSError:row['preference']=None
        return result
    @staticmethod
    def check_gpu(mode,topology):
        if mode not in MODES:raise ValueError('Неизвестное предпочтение GPU')
        if mode=='system':return
        available=any(not a['integrated'] for a in topology.get('adapters',[])) if mode=='high_performance' else topology.get('has_igpu')
        if not available or topology.get('error'):raise ValueError('Нужная GPU не подтверждена через DXCore')
    def validate_app(self,app,visible,backup):
        if app.get('pid') is None:
            path=app.get('path')
            if path not in backup['values'] or not eligible(path,0,{0}):raise ValueError('Закрытое приложение ранее не переключалось монитором')
            return path
        try:path=app_path(int(app['pid']),float(app['created']))
        except psutil.Error:raise ValueError('Приложение завершилось или недоступно. Обновите список')
        if not eligible(path,int(app['pid']),visible):raise ValueError('Это не обычное приложение с окном. Python, ComfyUI и системные процессы не изменяются')
        return path
    def commit(self,targets,backup):
        if not targets:return dict(applied=[],requires_app_restart=False,message='Предпочтение окна сохранено.')
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER,KEY,0,winreg.KEY_READ|winreg.KEY_WRITE) as key:
            staged=[]
            for path,mode in targets.items():
                try:value,kind=winreg.QueryValueEx(key,path)
                except FileNotFoundError:value=None;kind=winreg.REG_SZ
                if kind!=winreg.REG_SZ:raise ValueError('Неизвестный тип графических предпочтений Windows')
                updated=power_saving(value,MODES[mode])
                if path not in backup['values']:backup['values'][path]=dict(before=value,applied=updated)
                else:backup['values'][path]['applied']=updated
                staged.append((path,updated))
            write_json(self.path,backup)
            for path,value in staged:winreg.SetValueEx(key,path,0,winreg.REG_SZ,value)
            winreg.FlushKey(key)
        return dict(applied=[dict(path=path,name=Path(path).name,mode=mode) for path,mode in targets.items()],requires_app_restart=True,message='Предпочтения сохранены для '+str(len(targets))+' приложений. Перезапустите их, когда удобно. Они автоматически не закрываются.')
    def batch(self,apps,topology):
        if not isinstance(apps,list) or len(apps)>30:raise ValueError('Выберите не более 30 приложений')
        backup=self.backup();visible=visible_pids();targets={}
        for app in apps:
            mode=app['mode'];self.check_gpu(mode,topology)
            path=self.validate_app(app,visible,backup)
            if path in targets and targets[path]!=mode:raise ValueError('Для одного EXE указаны разные GPU')
            targets[path]=mode
        return self.commit(targets,backup)
    def apply(self,apps,topology,high_performance=False):
        mode='high_performance' if high_performance else 'power_saving';self.check_gpu(mode,topology)
        if not isinstance(apps,list) or len(apps)>30:raise ValueError('Выберите не более 30 приложений')
        backup=self.backup();visible=visible_pids();targets={self.validate_app(app,visible,backup):mode for app in apps}
        if high_performance:
            for path in backup['values']:
                if not eligible(path,0,{0}):raise ValueError('Недопустимое приложение в резервной копии')
                targets[path]=mode
        return self.commit(targets,backup)
    def restore(self):
        backup=self.backup()
        if not backup['values']:return dict(restored=[],conflicts=[])
        import winreg
        restored=[];conflicts=[]
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER,KEY,0,winreg.KEY_READ|winreg.KEY_WRITE) as key:
            for path,record in list(backup['values'].items()):
                try:current,kind=winreg.QueryValueEx(key,path)
                except FileNotFoundError:current=None;kind=winreg.REG_SZ
                if current!=record['applied'] or kind!=winreg.REG_SZ:conflicts.append(path);continue
                if record['before'] is None:winreg.DeleteValue(key,path)
                else:winreg.SetValueEx(key,path,0,winreg.REG_SZ,record['before'])
                restored.append(path);del backup['values'][path]
            winreg.FlushKey(key)
        write_json(self.path,backup)
        return dict(restored=restored,conflicts=conflicts)
