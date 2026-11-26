"""Install the pinned official Windows x64 Codex CLI into this Python environment."""
import base64
import hashlib
import os
from pathlib import Path
import shutil
import sys
import tarfile
import tempfile
import time
from urllib.request import urlopen

CODEX_VERSION = '0.171.0-win32-x64'
CODEX_HASH = base64.b64decode('HKWBK25tLQxdEg6svw0CrBf+v0bQhRyF8EBVdNqeRxErqpfFa/dfSar6r3sJt6tyPqozOtgz2BH8B2G3n/+gnQ==').hex()


def digest(path, algorithm='sha256'):
    with path.open('rb') as f:
        return hashlib.file_digest(f, algorithm).hexdigest()


def cached_download(url, path, expected, algorithm='sha256'):
    if path.is_file() and digest(path, algorithm) == expected:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    print('Downloading verified archive:', path.name, flush=True)
    for attempt in range(3):
        fd, tmp = tempfile.mkstemp(dir=path.parent)
        os.close(fd)
        partial = Path(tmp)
        try:
            with urlopen(url, timeout=90) as response, partial.open('wb') as dest:
                shutil.copyfileobj(response, dest)
            if digest(partial, algorithm) != expected:
                raise ValueError('Archive checksum mismatch: ' + path.name)
            partial.replace(path)
            return path
        except OSError:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
        finally:
            partial.unlink(missing_ok=True)


def archive_target(base, member):
    target = (base / member).resolve()
    if not target.is_relative_to(base.resolve()):
        raise ValueError('Archive member outside installation directory')
    return target


def codex_binary(root, supplied):
    if supplied:
        return require_exe(supplied, 'codex.exe')
    directory = root / 'tools' / ('codex-' + CODEX_VERSION)
    rel = Path('package/vendor/x86_64-pc-windows-msvc/bin/codex.exe')
    exe = directory / rel
    if exe.is_file():
        return exe
    archive = cached_download('https://registry.npmjs.org/@openai/codex/-/codex-' + CODEX_VERSION + '.tgz',
                              root / 'cache' / ('codex-' + CODEX_VERSION + '.tgz'), CODEX_HASH, 'sha512')
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
        stage = Path(tmp) / 'codex'
        with tarfile.open(archive, 'r:gz') as pack:
            for entry in pack:
                dest = archive_target(stage, entry.name)
                if entry.isdir():
                    dest.mkdir(parents=True, exist_ok=True)
                elif entry.isfile():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with pack.extractfile(entry) as src, dest.open('wb') as dst:
                        shutil.copyfileobj(src, dst)
                else:
                    raise ValueError('Unexpected entry in Codex package')
        require_exe(stage / rel, 'codex.exe')
        stage.rename(directory)
    return exe


def require_exe(path, name):
    path = Path(path).resolve()
    if path.name.lower() != name or not path.is_file():
        raise ValueError('An installed native ' + name + ' is required')
    return path



if __name__ == "__main__":
    print(codex_binary(Path(sys.prefix), None))
