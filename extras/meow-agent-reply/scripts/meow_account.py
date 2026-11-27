"""Interactive per-user setup. Only the DPAPI ciphertext is stored on disk."""

import ctypes
import getpass
import json
import os
import sys
import tempfile
from ctypes import wintypes
from pathlib import Path

from meow_agent import KEY


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _dpapi(value, *, protect):
    buffer = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(buffer, ctypes.c_void_p))
    result = Blob()
    api = ctypes.windll.crypt32
    operation = api.CryptProtectData if protect else api.CryptUnprotectData
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ValueError("MeoW credential cannot be processed for this Windows user.")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(buffer, 0, len(buffer))
        ctypes.memset(result.data, 0, result.size)
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def _nickname(value):
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or len(value) > 128
        or not value.isprintable()
        or value in (".", "..")
    ):
        raise ValueError("Enter a valid MeoW nickname.")
    return value


def _save(root, nickname, key):
    nickname = _nickname(nickname)
    if not KEY.fullmatch(key):
        raise ValueError("Invalid MeoW API key format.")
    root.mkdir(parents=True, exist_ok=True)
    target = root / "reply-account.json"
    encrypted = _dpapi(key.encode("utf-16-le"), protect=True)
    with tempfile.NamedTemporaryFile(dir=root, delete=False, mode="w", encoding="utf-8") as file:
        temp = Path(file.name)
    try:
        temp.write_text(
            json.dumps({"nickname": nickname, "protected_key": encrypted.hex()}), encoding="utf-8"
        )
        # On Windows rename refuses to replace a profile created by a concurrent setup.
        os.rename(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def configure_account(root):
    if (root / "reply-account.json").exists():
        return
    if not sys.stdin.isatty():
        raise ValueError("Run configure in your own interactive Windows terminal.")
    nickname = input("MeoW nickname: ").strip()
    key = getpass.getpass("MeoW API key (hidden): ")
    _save(root, nickname, key)


def load_account(root):
    path = root / "reply-account.json"
    if not path.is_file():
        raise ValueError("MeoW credential missing. Run python install_meow.py --configure locally.")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        nickname = _nickname(record["nickname"])
        ciphertext = bytes.fromhex(record["protected_key"])
        key = _dpapi(ciphertext, protect=False).decode("utf-16-le")
        if not KEY.fullmatch(key):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise ValueError("Invalid MeoW credential for the signed-in Windows user.") from None
    return nickname, key
