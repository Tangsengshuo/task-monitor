"""The installer and new delivery workers share the same managed CLI path."""
from pathlib import Path


CODEX_VERSION = "0.177.3-win32-x64"
ARCHIVE_SHA512 = "g/Z110M+NO7JN0xbQlGmR5WnTWIDSmzReURfSeJ6T7SW96DLQfvYF4GWL8Bh6asHrnAIlUYHugz44W9AFswIfg=="
EXE_PATH = Path("package/vendor/x86_64-pc-windows-msvc/bin/codex.exe")


def package_dir(root, version=CODEX_VERSION):
    return root / "tools" / ("codex-" + version)


def resolve_cli(root, configured):
    # A connected MCP host may still hand new workers the previous install path.
    if configured == package_dir(root, "0.171.0-win32-x64") / EXE_PATH:
        current = package_dir(root) / EXE_PATH
        if current.is_file():
            return current
    return configured
