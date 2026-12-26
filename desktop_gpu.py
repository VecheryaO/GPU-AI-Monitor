"""Read-only DXCore GPU classification and User32 physical display routing.

Application render preference is separate from the physical screen output.
"""
import ctypes as c
from ctypes import wintypes as w
import os
import re
import time
import uuid


class Guid(c.Structure):
    _fields_=[('bytes',c.c_ubyte*16)]
    def __init__(self,value):super().__init__((c.c_ubyte*16).from_buffer_copy(uuid.UUID(value).bytes_le))


def method(obj,index,result,*args):
    table=c.cast(obj,c.POINTER(c.POINTER(c.c_void_p))).contents
    return c.WINFUNCTYPE(result,c.c_void_p,*args)(table[index])


def dx_adapters():
    if os.name!='nt':raise OSError('DXCore доступен только в Windows')
    factory=c.c_void_p();listing=c.c_void_p();result=[]
    create=c.WinDLL('dxcore').DXCoreCreateAdapterFactory
    create.argtypes=[c.POINTER(Guid),c.POINTER(c.c_void_p)];create.restype=c.c_long
    if create(c.byref(Guid('78ee5945-c36e-4b13-a669-005dd11c0f06')),c.byref(factory))<0:raise OSError('DXCore factory недоступен')
    try:
        attribute=Guid('0c9ece4d-2f6e-4f01-8c96-e89e331b47b1')
        make=method(factory,3,c.c_long,c.c_uint,c.POINTER(Guid),c.POINTER(Guid),c.POINTER(c.c_void_p))
        if make(factory,1,c.byref(attribute),c.byref(Guid('526c7776-40e9-459b-b711-f32ad76dfc28')),c.byref(listing))<0:raise OSError('Список графических адаптеров DXCore недоступен')
        count=method(listing,4,c.c_uint)(listing)
        for i in range(count):
            adapter=c.c_void_p()
            if method(listing,3,c.c_long,c.c_uint,c.POINTER(Guid),c.POINTER(c.c_void_p))(listing,i,c.byref(Guid('f0db4c7f-fe5a-42a2-bd62-f2a6cf6fc83e')),c.byref(adapter))<0:continue
            try:
                get=method(adapter,6,c.c_long,c.c_uint,c.c_size_t,c.c_void_p)
                def prop(key,value):
                    if get(adapter,key,c.sizeof(value),c.byref(value))<0:raise OSError('DXCore property '+str(key))
                    return value
                size=c.c_size_t()
                if method(adapter,7,c.c_long,c.c_uint,c.POINTER(c.c_size_t))(adapter,2,c.byref(size))<0:raise OSError('Нет имени адаптера')
                name=c.create_string_buffer(size.value)
                if get(adapter,2,size.value,name)<0:raise OSError('Не удалось прочитать имя адаптера')
                hardware=prop(11,c.c_bool()).value
                if not hardware:continue
                ids=prop(3,(c.c_uint*4)())
                result.append(dict(name=name.value.decode('utf-8',errors='replace'),integrated=prop(12,c.c_bool()).value,
                    vendor=ids[0],device=ids[1],luid=prop(0,c.c_uint64()).value))
            finally:method(adapter,2,c.c_ulong)(adapter)
    finally:
        if listing:method(listing,2,c.c_ulong)(listing)
        if factory:method(factory,2,c.c_ulong)(factory)
    return result


class DisplayDevice(c.Structure):
    _fields_=[('cb',w.DWORD),('name',w.WCHAR*32),('description',w.WCHAR*128),('flags',w.DWORD),('device_id',w.WCHAR*128),('key',w.WCHAR*128)]


class Mode(c.Structure):
    _fields_=[('device',w.WCHAR*32),('spec',w.WORD),('driver',w.WORD),('size',w.WORD),('extra',w.WORD),('fields',w.DWORD),
        ('x',w.LONG),('y',w.LONG),('orientation',w.DWORD),('fixed',w.DWORD),('color',w.SHORT),('duplex',w.SHORT),
        ('y_resolution',w.SHORT),('tt',w.SHORT),('collate',w.SHORT),('form',w.WCHAR*32),('pixels',w.WORD),
        ('bits',w.DWORD),('width',w.DWORD),('height',w.DWORD),('flags',w.DWORD),('frequency',w.DWORD),
        ('icm',w.DWORD),('intent',w.DWORD),('media',w.DWORD),('dither',w.DWORD),('reserved1',w.DWORD),('reserved2',w.DWORD),('pan_x',w.DWORD),('pan_y',w.DWORD)]


def user32():
    api=c.WinDLL('user32',use_last_error=True)
    api.EnumDisplayDevicesW.argtypes=[w.LPCWSTR,w.DWORD,c.POINTER(DisplayDevice),w.DWORD];api.EnumDisplayDevicesW.restype=w.BOOL
    api.EnumDisplaySettingsExW.argtypes=[w.LPCWSTR,w.DWORD,c.POINTER(Mode),w.DWORD];api.EnumDisplaySettingsExW.restype=w.BOOL
    return api


def displays():
    api=user32();rows=[]
    for index in range(64):
        device=DisplayDevice();device.cb=c.sizeof(device)
        if not api.EnumDisplayDevicesW(None,index,c.byref(device),0):break
        if device.flags&8:continue  # Mirroring driver, not a physical desktop output.
        match=re.search(r'VEN_([0-9A-F]{4})&DEV_([0-9A-F]{4})',device.device_id,re.I)
        row=dict(id=device.name,name=device.description,attached=bool(device.flags&1),primary=bool(device.flags&4),
            vendor=int(match[1],16) if match else None,device=int(match[2],16) if match else None)
        if row['attached']:
            mode=Mode();mode.size=c.sizeof(mode)
            if api.EnumDisplaySettingsExW(device.name,0xffffffff,c.byref(mode),0):
                row.update(x=mode.x,y=mode.y,width=mode.width,height=mode.height,hz=mode.frequency)
        rows.append(row)
    return rows


def summarize(adapters,outputs,error=None):
    by_id={(a['vendor'],a['device']):a for a in adapters}
    for display in outputs:
        adapter=by_id.get((display.get('vendor'),display.get('device')))
        display['integrated']=adapter['integrated'] if adapter else None
    integrated=[a for a in adapters if a['integrated']]
    active=[d for d in outputs if d['attached']]
    targets=[d for d in active if d['integrated'] is True]
    primary=next((d for d in active if d['primary']),None)
    state='unknown' if error else 'no_igpu' if not integrated else 'cable_required' if not targets else 'igpu_primary' if primary and primary['integrated'] else 'ready'
    return dict(updated=time.time(),adapters=adapters,displays=outputs,has_igpu=bool(integrated),state=state,error=error,
        primary=primary,targets=targets,all_desktop_on_igpu=bool(active) and all(d['integrated'] is True for d in active))


def inspect():
    try:return summarize(dx_adapters(),displays())
    except (OSError,AttributeError,ValueError) as error:
        try:outputs=displays()
        except (OSError,AttributeError):outputs=[]
        return summarize([],outputs,'Не удалось подтвердить тип GPU через DXCore: '+str(error))
