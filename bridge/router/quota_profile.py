"""Windows-only agy profiles for subscription probes, never interactive work."""
from pathlib import Path


def isolated_cli(parent, *, trigger=False):
    # A detached process can still spawn visible console children. Keep both
    # project discovery and per-user plugin/MCP discovery out of real projects.
    base = Path(parent["LOCALAPPDATA"])
    if not base.is_absolute():
        raise ValueError("Quota probes require an absolute LOCALAPPDATA")
    root = base / "TaskMonitor" / ("quota-trigger-cli" if trigger else "quota-cli")
    root.mkdir(parents=True, exist_ok=True)
    blocked = {"ANTIGRAVITY_GEMINI_DIR", "ANTIGRAVITY_CONFIG_REL_DIR",
               "ANTIGRAVITY_APP_DATA_DIR", "HOME", "USERPROFILE", "AGY_CLI_DISABLE_AUTO_UPDATE"}
    env = {key: value for key, value in parent.items() if key.upper() not in blocked}
    env.update(HOME=str(root), USERPROFILE=str(root), AGY_CLI_DISABLE_AUTO_UPDATE="true")
    return root, env
