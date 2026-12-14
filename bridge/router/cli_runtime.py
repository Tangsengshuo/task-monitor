"""Discover installed Windows CLIs afresh, caching only unchanged files' versions."""
from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

if __package__:
    from . import codex_runtime
else:
    import codex_runtime


@dataclass(frozen=True)
class Installed:
    path: Path
    version: str
    source: str


def _store():
    # The package registration changes even when the parent process keeps an old PATH.
    import winreg
    repo = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, repo) as key:
            for index in range(winreg.QueryInfoKey(key)[0]):
                name = winreg.EnumKey(key, index)
                if not re.fullmatch(r"OpenAI\.Codex_[^\\]+__2p2nqsd0c76g0", name, re.I):
                    continue
                try:
                    with winreg.OpenKey(key, name) as package:
                        folder = winreg.QueryValueEx(package, "PackageRootFolder")[0]
                    yield Path(folder) / "app/resources/codex.exe"
                except OSError:
                    continue
    except OSError:
        return


def _search_dirs():
    import winreg
    # Read the installed PATH too: a long-lived host misses later installer changes.
    for hive, key in ((winreg.HKEY_CURRENT_USER, "Environment"),
                      (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
        try:
            with winreg.OpenKey(hive, key) as handle:
                value = winreg.QueryValueEx(handle, "Path")[0]
            yield from os.path.expandvars(value).split(os.pathsep)
        except OSError:
            continue


def candidates(name):
    configured = os.environ.get(name.upper() + "_BIN")
    if configured:
        yield Path(configured), "env"
    if name == "codex":
        for path in _store():
            yield path, "Store"
        for folder in (Path(sys.prefix) / "tools").glob("codex-*-win32-x64"):
            yield folder / codex_runtime.EXE_PATH, "managed"
        if os.environ.get("APPDATA"):
            npm = Path(os.environ["APPDATA"]) / "npm/node_modules/@openai"
            for base in (npm, npm / "codex/node_modules/@openai"):
                yield base / "codex-win32-x64" / codex_runtime.EXE_PATH.relative_to("package"), "npm"
    if os.environ.get("LOCALAPPDATA"):
        local = Path(os.environ["LOCALAPPDATA"])
        if name == "agy":
            yield local / "agy/bin/agy.exe", "standalone"
        winget = local / "Microsoft/WinGet"
        package = "Google.AntigravityCLI" if name == "agy" else "OpenAI.Codex"
        for folder in (winget / "Packages").glob(package + "_*"):
            yield folder / (name + ".exe"), "WinGet"
        yield winget / "Links" / (name + ".exe"), "WinGet"
    yield Path.home() / ".local/bin" / (name + ".exe"), "standalone"
    # Never let an agent's project, a relative entry or a .cmd shim supply the CLI.
    for entry in _search_dirs():
        directory = Path(entry.strip('"'))
        if directory.is_absolute() and directory != Path.cwd() and directory.name.lower() != "windowsapps":
            yield directory / (name + ".exe"), "PATH"


@lru_cache(maxsize=64)
def _version(name, path, fingerprint):
    env = dict(os.environ, AGY_CLI_DISABLE_AUTO_UPDATE="true")
    result = subprocess.run([str(path), "--version"], cwd=path.parent, env=env,
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True)
    prefix = r"codex-cli\s+" if name == "codex" else r"(?:agy(?: version)?\s+)?"
    match = re.search(r"(?im)^" + prefix + r"v?(\d+\.\d+\.\d+)(?:\+[\w.-]+)?\s*$",
                      (result.stdout + b"\n" + result.stderr).decode("utf-8", "replace"))
    if not match:
        raise ValueError("Unexpected CLI version")
    return match[1]


def version(name, path):
    info = path.stat()
    return _version(name, path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))


def latest(name):
    if name not in ("agy", "codex"):
        raise ValueError("Unknown CLI")
    if os.name != "nt":
        path = shutil.which(os.environ.get(name.upper() + "_BIN") or name) or shutil.which(name)
        if not path:
            raise FileNotFoundError(name)
        return Installed(Path(path), "", "PATH")
    seen = set()
    found = []
    for candidate, source in candidates(name):
        if not candidate.is_absolute() or candidate.name.lower() != name + ".exe":
            continue
        try:
            if not candidate.is_file():
                continue
            path = candidate.resolve(strict=True)
            if path in seen or path.name.lower() != name + ".exe":
                continue
            seen.add(path)
            found.append(Installed(path, version(name, path), source))
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            continue
    if not found:
        raise FileNotFoundError(f"No usable stable {name}.exe found. Check {name.upper()}_BIN and --version.")
    # max preserves the first candidate (explicit config) when versions match.
    return max(found, key=lambda item: tuple(map(int, item.version.split("."))))
