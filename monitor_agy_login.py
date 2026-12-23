"""Check local login evidence without starting Antigravity or opening a window."""
import ctypes
from ctypes import wintypes
from datetime import datetime
import os
from pathlib import Path
import re
import tempfile
import time


CLI_LOG = Path('.gemini/antigravity-cli/cli.log')
_LOGIN_REQUIRED = re.compile(
    rb'invalid_grant|invalid_token|login_required|token (?:has been )?revoked|no refresh token')
_TEMPORARY = re.compile(
    rb'internal_failure|temporarily_unavailable|server_error|internal server error|bad gateway|'
    rb'service unavailable|too many requests|timeout|timed out|deadline exceeded|'
    rb'connection (?:reset|refused|aborted)|dial tcp|no such host|network is unreachable|'
    rb'unexpected eof|(?:http\S* |status(?: code)?[ :=]+|cannot fetch token: )(?:429|5\d\d)\b')


def auth_problem(detail):
    detail = detail.lower()
    if _LOGIN_REQUIRED.search(detail):
        return 'login'
    if _TEMPORARY.search(detail):
        return 'retry'
    return None


def refresh_problem(lines):
    """Only consider refresh diagnostics from the last silent login attempt."""
    failed = False
    for line in reversed(lines):
        line = line.lower()
        if b'printmode.go:' in line:
            if b'silent auth failed' in line and not failed:
                failed = True
                continue
            if b'silent auth' in line or b'print mode: starting' in line:
                break
        if b'token refresh failed:' in line or b'keyringauth: saved token invalid:' in line:
            problem = auth_problem(line.partition(b'] ')[2] or line)
            if problem:
                return problem
    return None


def log_mark(path):
    try:
        with path.open('rb') as stream:
            return os.fstat(stream.fileno())
    except FileNotFoundError:
        return None


def log_tail(path, before=None):
    """agy can append to cli.log or replace the link with a new file."""
    try:
        with path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            offset = 0
            if before and os.path.samestat(before, stat) and stat.st_size >= before.st_size:
                offset = before.st_size
            stream.seek(max(offset, stat.st_size - 262144))
            return stream.read(262144).splitlines(), datetime.fromtimestamp(stat.st_mtime)
    except OSError:
        return [], None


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


def log_event(path, *, temporary=False):
    lines, mtime = log_tail(path)
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        if b'server_oauth.go:' in line and b'] OAuth: authenticated successfully as ' in line:
            signed_in = True
        elif b'printmode.go:' in line and b'] Print mode: silent auth succeeded' in line:
            signed_in = True
        elif b'printmode.go:' in line and b'] Print mode: silent auth failed' in line:
            signed_in = False
        else:
            continue
        transient = not signed_in and refresh_problem(lines[:index+1]) == 'retry'
        if transient != temporary:
            return 0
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
        file.write(('denied:' if event < 0 else '') + str(event))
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
        stored = path.read_text()
        previous = float(stored.removeprefix('denied:'))
    except (OSError,ValueError):
        stored = ''
        previous = 0
    log = Path.home() / CLI_LOG
    credential = credential_time()
    local = log_event(log)
    event = max((previous, local, credential), key=abs)
    # Older versions cached a denial at process exit even for a failed refresh.
    # Only release that latch with a matching timestamp and a saved credential.
    legacy = previous < 0 and not stored.startswith('denied:')
    if legacy and credential and event == previous and local > -credential:
        for source in (log, path.parent / 'quota-cli' / CLI_LOG):
            failure = log_event(source, temporary=True)
            if failure < 0 and 0 <= failure - previous <= 5:
                event = max(credential, local)
                break
    if event != previous or (legacy and credential):
        save_event(path,event)
    return bool(credential) and event > 0


def remember_denial():
    if os.name == 'nt':
        save_event(state_path(),-time.time())
