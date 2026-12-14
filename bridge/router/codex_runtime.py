"""Verified fallback package for machines without an installed Codex CLI."""
from pathlib import Path


CODEX_VERSION = "0.177.3-win32-x64"
ARCHIVE_SHA512 = "g/Z110M+NO7JN0xbQlGmR5WnTWIDSmzReURfSeJ6T7SW96DLQfvYF4GWL8Bh6asHrnAIlUYHugz44W9AFswIfg=="
EXE_PATH = Path("package/vendor/x86_64-pc-windows-msvc/bin/codex.exe")


def package_dir(root, version=CODEX_VERSION):
    return root / "tools" / ("codex-" + version)
