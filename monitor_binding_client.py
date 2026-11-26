"""Local binding administration for this installation of Task Monitor."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parent
ROUTER = ROOT / "bridge/router/router.py"
PROTOCOL = "task-monitor.bindings/1"


def apply_monitor_profile():
    """Read public registration settings used by the monitor and quota sampler."""
    config = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    try:
        entry = tomllib.loads(config.read_text(encoding="utf-8-sig"))["mcp_servers"]["agent-bridge"]
        if entry.get("enabled", True) is not True or entry.get("args") != [str(ROUTER)]:
            return
        env = entry.get("env", {})
        for key in ("AGY_BIN", "CODEX_BIN", "AGENT_BRIDGE_BINDINGS_DIR", "DSH_HOME", "AGENT_MONITOR_AGY_QUOTA",
                    "ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
            if key in env:
                os.environ.setdefault(key, env[key])
    except (OSError, KeyError, ValueError):
        pass


def bridge_call(args):
    config = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    entry = tomllib.loads(config.read_text(encoding="utf-8-sig")).get("mcp_servers", {}).get("agent-bridge")
    if not entry or entry.get("enabled", True) is not True:
        raise ValueError("此配置未启用 agent-bridge。")
    paths = entry.get("args", [])
    if len(paths) != 1 or Path(paths[0]).resolve() != ROUTER:
        raise ValueError("当前配置指向其他桥接。请打开与此公开版安装对应的配置。")
    env = entry.get("env", {})
    state = Path(os.environ.get("AGENT_BRIDGE_BINDINGS_DIR") or Path(os.environ["APPDATA"]) / "TaskMonitorBridge")
    configured = Path(env.get("AGENT_BRIDGE_BINDINGS_DIR", ""))
    if not configured.is_absolute() or not state.is_absolute() or configured.resolve() != state.resolve():
        raise ValueError("监视器与桥接的状态目录不一致。请核对环境并重新运行安装器。")
    # Launch our own Python and known module, never a command from another registration.
    request = {"protocol": PROTOCOL, "state_dir": str(state.resolve()), "request": args}
    response = subprocess.run(
        [sys.executable, str(ROUTER), "--monitor-bindings"],
        input=json.dumps(request).encode("utf-8"), capture_output=True, check=True,
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=15, env={**os.environ, **env},
    )
    reply = json.loads(response.stdout)
    if reply.get("protocol") != PROTOCOL or reply.get("state_dir") != request["state_dir"]:
        raise ValueError("桥接绑定接口版本或状态目录不匹配。")
    if "error" in reply:
        raise ValueError(reply["error"])
    return reply["result"]
