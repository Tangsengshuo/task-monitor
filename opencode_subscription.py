"""Read the same OpenCode Go subscription endpoint as the DSH quality router."""
import json
import os
from pathlib import Path
import urllib.request
import tomllib
from functools import lru_cache

@lru_cache(maxsize=1)
def dsh_home():
    """Find the same profile that the configured DSH collaboration plugin uses."""
    if os.environ.get("DSH_HOME"):
        return Path(os.environ["DSH_HOME"])
    codex=Path(os.environ.get("CODEX_HOME") or Path.home()/".codex")
    try:
        config=tomllib.loads((codex/"config.toml").read_text(encoding="utf-8-sig"))
        manifest=Path(config["mcp_servers"]["agent-bridge"]["env"]["BRIDGE_DSH_MCP"])
        plugin=json.loads(manifest.read_text(encoding="utf-8-sig"))["mcpServers"]["deepseek-harness"]
        for arg in plugin.get("args",[]):
            script=Path(arg)
            if script.is_absolute() and script.name=="codex-bridge-launch.py":
                return script.parents[1]/".local/home"
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None

class NoAccountRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def fetch_usage(home=None):
    import yaml
    home=Path(home) if home is not None else dsh_home()
    if home is None:
        raise ValueError("未配置 DSH 数据源")
    settings=yaml.safe_load((home/"settings.yaml").read_text(encoding="utf-8-sig"))
    ref=settings.get("llm-pi-ai",{}).get("providers",{}).get("opencode-go",{}).get("apiKeyEnv")
    if not ref:raise ValueError("未配置 OpenCode Go")
    key=os.environ.get(ref)
    if not key:
        key=yaml.safe_load((home/".credentials.yaml").read_text(encoding="utf-8-sig")).get("refs",{}).get(ref)
    if not key:raise ValueError("缺少 Go 账户凭据")
    req=urllib.request.Request("https://opencode.ai/zen/go/v1/usage",headers={"Authorization":"Bearer "+key,"Accept":"application/json","User-Agent":"DSH/2.0"})
    with urllib.request.build_opener(NoAccountRedirect).open(req,timeout=8) as response:
        data=json.load(response)
    if not isinstance(data.get("usage"),dict):raise ValueError("服务未返回额度")
    return data["usage"]
