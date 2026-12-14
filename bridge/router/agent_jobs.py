"""Public MCP discovery and stateless parallel CLI jobs."""
import asyncio
import json
import os
from pathlib import Path
import tempfile

from mcp import types

import desktop
import executor
import handoff
import routes

PROVIDERS = {"antigravity_agent": "Gemini", "claude_agent": "Claude", "codex_agent": "Codex"}
CLI = {"Claude": "claude", "Codex": "codex", "Gemini": "agy"}
MAX_PARALLEL_JOBS = 32


async def discover(args, dispatch, check_permission):
    probe = args.get("probe", "installed")
    if probe not in ("installed", "auth", "serve"):
        raise ValueError("Unknown probe.")
    if probe != "installed":
        check_permission()

    async def one(tool, provider):
        row = {"tool": tool, "cli": CLI[provider], "installed": False}
        try:
            selected = await asyncio.to_thread(executor.installation, provider)
            path = str(selected.path)
        except executor.BeforeSend:
            return row
        row.update(installed=True, path=path, source=selected.source, version=selected.version)
        if probe == "installed":
            return row
        timeout = executor.cli_timeout(args.get("timeout_seconds", 0), 15 if probe == "auth" else 120)
        if probe == "auth" and provider == "Gemini":
            return {**row, "auth":"unknown"}
        try:
            if probe == "auth":
                flags = ["login", "status"] if provider == "Codex" else ["auth", "status"]
                process = await asyncio.create_subprocess_exec(path, *flags, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL, creationflags=0x08000000)
                try:
                    code = await asyncio.wait_for(process.wait(), timeout)
                except (TimeoutError, asyncio.CancelledError):
                    executor.stop_tree(process)
                    await process.wait()
                    raise
                row["auth"] = "ok" if code == 0 else "unavailable"
            else:
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as cwd:
                    r = await dispatch(tool, {"working_dir": cwd, "task": "Reply only PONG", "timeout_seconds": timeout})
                row["serve"] = "ok" if (r.structuredContent or {}).get("answer", "").strip() == "PONG" else "failed"
        except (OSError, ValueError, TimeoutError):
            row[probe] = "failed"
        return row

    rows = await asyncio.gather(*(one(tool, provider) for tool, provider in PROVIDERS.items()))
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(rows, ensure_ascii=False))])


async def parallel(args, source, sid, dispatch):
    jobs = args["jobs"]
    if len(jobs) > MAX_PARALLEL_JOBS:
        raise ValueError(f"At most {MAX_PARALLEL_JOBS} jobs can be dispatched per call.")
    if not jobs:
        raise ValueError("Pass a nonempty jobs array.")
    requested = args.get("max_concurrency", 0)
    if type(requested) not in (int, float):
        raise ValueError("max_concurrency must be a number.")
    limit = int(requested) if 1 <= requested < len(jobs) else len(jobs)
    plans = []
    for job in jobs:
        tool = job["agent"]
        provider = PROVIDERS[tool]
        options = {key:value for key, value in job.items() if key != "agent"}
        if not isinstance(options.get("task"), str) or not options["task"].strip():
            raise ValueError("Empty job task.")
        supplied = options.get("working_dir")
        options["working_dir"] = routes.workspace(source, sid, supplied if sid else supplied or str(Path.cwd()))
        if provider == "Gemini" and source == "Codex" and sid:
            with routes.transaction() as db:
                if (handoff.lookup(db, sid) or routes.edge(db, source, sid, provider).get("task_id") in
                        (desktop.DESKTOP, desktop.CHAT_ONLY)):
                    raise ValueError("Use antigravity_agent for a desktop binding or handoff.")
        if "sandbox" in options and provider != "Gemini":
            raise ValueError("sandbox is an Antigravity option.")
        if "timeout_seconds" in options:
            options["timeout_seconds"] = executor.cli_timeout(options["timeout_seconds"])
        executor.invocation(provider, options, None, os.environ, preflight=True)
        plans.append((tool, options))
    gate = asyncio.Semaphore(limit)

    async def one(index, tool, options):
        async with gate:
            try:
                result = await dispatch(tool, options)
                text = "\n".join(c.text for c in result.content if c.type == "text")
                return index, tool, bool(result.isError), text
            except Exception as exc:
                return index, tool, True, str(exc)

    rows = await asyncio.gather(*(one(i, *plan) for i, plan in enumerate(plans)))
    failed = [str(index) for index, _, bad, _ in rows if bad]
    summary = f"parallel_agents: {len(rows)} job(s), max_concurrency={limit}, {len(failed)} reported error(s)"
    if failed:
        summary += " in job(s) [" + " ".join(failed) + "]"
    blocks = [summary + ".\n"]
    for index, name, _, text in rows:
        blocks.append(f"\n===== job {index}: {name} =====\n{text}")
        if not text.endswith("\n"):
            blocks.append("\n")
    return types.CallToolResult(content=[types.TextContent(type="text", text="".join(blocks))])
