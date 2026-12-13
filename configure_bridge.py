"""Register the local bridge with the two desktop clients, or verify the registration."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import tomllib

from dsh_setup import plan_dsh
from dispatch_setup import plan_dispatch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import tomlkit

ROOT = Path(__file__).resolve().parent
ROUTER = ROOT / "bridge/router/router.py"
NAME = "agent-bridge"


def registration(client, opts):
    env = {"BRIDGE_CLIENT": client, "CODEX_HOME": str(opts.codex_config.resolve().parent)}
    for key, val in (("AGY_BIN", opts.agy_bin), ("CODEX_BIN", opts.codex_bin),
                     ("CLAUDE_BIN", opts.claude_bin), ("BRIDGE_DSH_MCP", opts.dsh_manifest)):
        if val:
            path = Path(val).resolve(strict=True)
            if not path.is_file():
                raise ValueError(f"{key} needs a file.")
            env[key] = str(path)
    if opts.dsh_root:
        env["DSH_HOME"] = str((opts.dsh_root / ".local/home").resolve())
    if opts.agy_provider:
        env["TASK_MONITOR_AGY_PROVIDER"] = opts.agy_provider
    if opts.subscription_quota:
        env["AGENT_MONITOR_AGY_QUOTA"] = opts.subscription_quota
    if opts.desktop_delivery:
        env["TASK_MONITOR_DESKTOP_DELIVERY"] = opts.desktop_delivery
    entry = {"command": sys.executable, "args": [str(ROUTER)], "env": env}
    if client == "Codex":
        entry["tool_timeout_sec"] = 1950
    return entry


def plan(path, client, opts):
    old = path.read_bytes() if path.exists() else None
    raw = (old or b"").decode("utf-8-sig")
    if client == "Codex":
        doc = tomlkit.parse(raw)
        servers = doc.setdefault("mcp_servers", tomlkit.table())
    else:
        doc = json.loads(raw) if raw.strip() else {}
        servers = doc.setdefault("mcpServers", {})
    entry = registration(client, opts)
    prior = servers.get(NAME)
    if prior is not None:
        if prior.get("args") != [str(ROUTER)]:
            if not opts.replace_existing:
                raise ValueError(f"{path} registers a different {NAME}. Use a separate profile or --replace-existing.")
            for key in ("enabled", "disabled"):
                if key in prior:
                    entry[key] = prior[key]
            for key, value in prior.get("env", {}).items():
                if key.upper() in {"AGY_BIN", "CODEX_BIN", "CLAUDE_BIN", "BRIDGE_DSH_MCP", "DSH_HOME",
                                   "ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"}:
                    entry["env"].setdefault(key.upper(), value)
        else:
            entry = {**prior, **entry, "env": {**prior.get("env", {}), **entry["env"]}}
    env = entry["env"]
    env.setdefault("TASK_MONITOR_AGY_PROVIDER", "configured")
    env.setdefault("TASK_MONITOR_DESKTOP_DELIVERY", "1")
    env.setdefault("AGENT_MONITOR_AGY_QUOTA", "1")
    state = Path(os.environ.get("AGENT_BRIDGE_BINDINGS_DIR") or
                 entry["env"].get("AGENT_BRIDGE_BINDINGS_DIR") or Path(os.environ["APPDATA"]) / "TaskMonitorBridge")
    if not state.is_absolute():
        raise ValueError("AGENT_BRIDGE_BINDINGS_DIR must be absolute.")
    entry["env"]["AGENT_BRIDGE_BINDINGS_DIR"] = str(state.resolve())
    if prior == entry:
        return old, old, entry
    servers[NAME] = entry
    contents = tomlkit.dumps(doc) if client == "Codex" else json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    return old, contents.encode("utf-8"), entry


def replace(path, expected, data):
    if (path.read_bytes() if path.exists() else None) != expected:
        raise RuntimeError(f"Configuration changed while preparing the update: {path}")
    if data is None:
        path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stage:
        temp = Path(stage.name)
        stage.write(data)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


async def probe(entry, client):
    params = StdioServerParameters(command=entry["command"], args=entry["args"],
                                   env={**os.environ, **entry["env"]})
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()
        names = {tool.name for tool in (await session.list_tools()).tools}
        required = {"codex_agent", "antigravity_agent", "antigravity_binding", "antigravity_handoff",
                    "dsh_agent", "dsh_result", "peer_binding", "list_agents", "parallel_agents", "claude_agent"}
        if client == "Gemini":
            required.add("codex_result")
        if not required <= names:
            raise RuntimeError(f"{client}: missing {sorted(required - names)}")
        result = await session.call_tool("list_agents", {"probe":"installed"})
        if result.isError:
            raise RuntimeError(f"{client}: CLI probe failed")
        rows = json.loads(result.content[0].text)
        print(f"{client} MCP OK. " + ", ".join(f"{r['tool']}={'installed' if r['installed'] else 'missing'}" for r in rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-config", type=Path, default=Path(os.getenv("CODEX_HOME") or Path.home()/".codex")/"config.toml")
    parser.add_argument("--agy-config", type=Path, default=Path.home()/".gemini/config/mcp_config.json")
    parser.add_argument("--codex-bin", type=Path)
    parser.add_argument("--agy-bin", type=Path)
    parser.add_argument("--claude-bin", type=Path)
    parser.add_argument("--agy-provider", choices=("api", "configured"))
    parser.add_argument("--desktop-delivery", choices=("0", "1"))
    parser.add_argument("--subscription-quota", choices=("0", "1"))
    parser.add_argument("--replace-existing", action="store_true")
    parser.add_argument("--dsh-root", type=Path)
    parser.add_argument("--dsh-manifest", type=Path)
    parser.add_argument("--check", action="store_true")
    opts = parser.parse_args()
    targets = [(opts.codex_config.resolve(), "Codex"), (opts.agy_config.resolve(), "Gemini")]
    if targets[0][0] == targets[1][0]:
        raise ValueError("Use separate client configuration files.")
    if not opts.dsh_root and not opts.dsh_manifest and opts.codex_config.is_file():
        existing=tomllib.loads(opts.codex_config.read_text(encoding="utf-8-sig"))
        server=existing.get("mcp_servers",{}).get(NAME,{})
        prior=server.get("env",{})
        # A normal reinstall of an already paired, enabled installation carries its adapter.
        paired=prior.get("DSH_HOME")
        manifest=prior.get("BRIDGE_DSH_MCP")
        if (server.get("enabled",True) and not server.get("disabled",False) and
                existing.get("plugins",{}).get("dsh-collaborator@personal",{}).get("enabled") is True and
                paired and manifest and Path(paired).is_absolute() and Path(paired).parts[-2:]==(".local","home")
                and Path(manifest).is_file() and Path(paired).is_dir()):
            opts.dsh_root=Path(paired).resolve().parents[1]
            opts.dsh_manifest=Path(manifest)
    if opts.dsh_root:
        home = opts.codex_config.resolve().parent
        cfg = tomllib.loads(opts.codex_config.read_text(encoding="utf-8-sig"))
        if cfg.get("plugins", {}).get("dsh-collaborator@personal", {}).get("enabled") is not True:
            raise ValueError("Enable the DSH collaborator plugin in the selected Codex profile.")
        if not opts.dsh_manifest:
            files = (home/"plugins/cache/personal/dsh-collaborator").glob("*/.mcp.json")
            opts.dsh_manifest = max(files, key=lambda f:f.stat().st_mtime, default=None)
        if not opts.dsh_manifest or "deepseek-harness" not in json.loads(opts.dsh_manifest.read_text(encoding="utf-8-sig")).get("mcpServers", {}):
            raise ValueError("Provide the enabled plugin manifest with --dsh-manifest.")
    changes = [(path, client, *plan(path, client, opts)) for path, client in targets]
    if len({Path(entry["env"]["AGENT_BRIDGE_BINDINGS_DIR"]) for *_, entry in changes}) != 1:
        raise ValueError("Client configurations select different route directories. Set AGENT_BRIDGE_BINDINGS_DIR.")
    files = [(path, old, new) for path, _, old, new, _ in changes]
    if opts.dsh_root:
        settings = changes[0][-1]
        keys = {"AGY_BIN", "CODEX_BIN", "CLAUDE_BIN", "BRIDGE_DSH_MCP", "CODEX_HOME", "DSH_HOME",
                "AGENT_BRIDGE_BINDINGS_DIR", "TASK_MONITOR_AGY_PROVIDER", "TASK_MONITOR_MODELS"}
        env = {key: val for key, val in settings["env"].items() if key in keys}
        settings = {"command": settings["command"], "args": settings["args"], "env": {**env, "BRIDGE_CLIENT":"DSH"}}
        native = plan_dsh(opts.dsh_root.resolve(), ROUTER.parent, settings)
        files.extend(plan_dispatch(opts.dsh_root, native, manifest=opts.dsh_manifest, codex_home=home))
    written = []
    try:
        for path, old, new in files:
            if old != new:
                if opts.check:
                    raise ValueError(f"Registration missing or out of date: {path}")
                if old is not None:
                    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name+".bak-", delete=False) as backup:
                        backup.write(old)
                replace(path, old, new)
                written.append((path, new, old))
        for _, client, _, _, entry in changes:
            if entry.get("enabled", True) is False or entry.get("disabled", False) is True:
                print(f"{client} MCP disabled in this profile. Skipping probe.")
                continue
            asyncio.run(asyncio.wait_for(probe(entry, client), timeout=30))
    except BaseException:
        for change in reversed(written):
            replace(*change)
        raise


if __name__ == "__main__":
    main()
