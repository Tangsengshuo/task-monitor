"""Check local login evidence without starting Antigravity or opening a window."""
import ctypes
from ctypes import wintypes
from datetime import datetime
import os
from pathlib import Path
import re
import tempfile
import time


def credential_time():
    """Read only the LastWritten field for Antigravity's Windows credential."""
    class Header(ctypes.Structure):
        _fields_ = [('flags',wintypes.DWORD),('kind',wintypes.DWORD),
                    ('target',ctypes.c_void_p),('comment',ctypes.c_void_p),('written',wintypes.FILETIME)]

    ptr = ctypes.POINTER(Header)()
    api = ctypes.windll.advapi32
    if not api.CredReadW('gemini:antigravity',1,0,ctypes.byref(ptr)):
        return 0
    try:
        stamp = ptr.contents.written
        return ((stamp.dwHighDateTime << 32) | stamp.dwLowDateTime) / 1e7 - 11644473600
    finally:
        api.CredFree(ptr)


def log_event(path):
    try:
        with path.open('rb') as stream:
            mtime = datetime.fromtimestamp(os.fstat(stream.fileno()).st_mtime)
            stream.seek(max(0, stream.seek(0,2) - 262144))
            lines = stream.read().splitlines()
    except OSError:
        return 0
    for line in reversed(lines):
        if b'server_oauth.go:' in line and b'] OAuth: authenticated successfully as ' in line:
            signed_in = True
        elif b'printmode.go:' in line and b'] Print mode: silent auth succeeded' in line:
            signed_in = True
        elif b'printmode.go:' in line and b'] Print mode: silent auth failed' in line:
            signed_in = False
        else:
            continue
        stamp = re.match(rb'^\w(\d{4} \d\d:\d\d:\d\d\.\d{1,6}) ',line)
        if stamp:
            try:
                moment = datetime.strptime(str(mtime.year)+stamp[1].decode(),'%Y%m%d %H:%M:%S.%f')
                if (moment-mtime).days > 180:
                    moment = moment.replace(year=moment.year-1)
                return moment.timestamp() * (1 if signed_in else -1)
            except ValueError:
                continue
    return 0


def state_path():
    return Path(os.environ['LOCALAPPDATA'])/'TaskMonitor'/'agy-quota-login.state'


def save_event(path, event):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,mode='w',delete=False) as file:
        file.write(str(event))
        tmp = Path(file.name)
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def ready():
    if os.name != 'nt':
        return True
    path = state_path()
    try:
        previous = float(path.read_text())
    except (OSError,ValueError):
        previous = 0
    log = Path.home()/'.gemini/antigravity-cli/cli.log'
    event = max((previous,log_event(log),credential_time()), key=abs)
    if event != previous:
        save_event(path,event)
    return event > 0


def remember_denial():
    if os.name == 'nt':
        save_event(state_path(),-time.time())
