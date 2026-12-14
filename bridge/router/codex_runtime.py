"""The installer and new delivery workers share the same managed CLI path."""
import json
import os
from pathlib import Path


CODEX_VERSION = "0.177.3-win32-x64"
ARCHIVE_SHA512 = "g/Z110M+NO7JN0xbQlGmR5WnTWIDSmzReURfSeJ6T7SW96DLQfvYF4GWL8Bh6asHrnAIlUYHugz44W9AFswIfg=="
EXE_PATH = Path("package/vendor/x86_64-pc-windows-msvc/bin/codex.exe")


def package_dir(root, version=CODEX_VERSION):
    return root / "tools" / ("codex-" + version)


def stale_gemini_launcher(configured, current):
    """Honor a migrated registration even if a running Gemini host cached the npm launcher."""
    local = os.environ.get("LOCALAPPDATA")
    if not local or os.environ.get("BRIDGE_CLIENT") != "Gemini":
        return False
    legacy = Path(local) / "Programs/agent-bridge/codex-cli/node_modules/@openai/codex-win32-x64"
    if configured != legacy / EXE_PATH.relative_to("package"):
        return False
    # Never execute a path supplied by a different registration. The only
    # replacement allowed here is this installation's bundled executable.
    try:
        config = Path.home() / ".gemini/config/mcp_config.json"
        entry = json.loads(config.read_text(encoding="utf-8-sig"))["mcpServers"]["agent-bridge"]
        return (entry["args"] == [str(Path(__file__).resolve().with_name("router.py"))]
                and not entry.get("disabled") and entry.get("enabled", True)
                and Path(entry["env"]["CODEX_BIN"]) == current)
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return False


def resolve_cli(root, configured):
    # A connected MCP host may still hand new workers the previous install path.
    current = package_dir(root) / EXE_PATH
    if (configured == package_dir(root, "0.171.0-win32-x64") / EXE_PATH
            or stale_gemini_launcher(configured, current)) and current.is_file():
        return current
    return configured
