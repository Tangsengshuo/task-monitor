"""Run one official CLI in a specified project and verify its terminal receipt."""
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import psutil

import codex_runtime
import live_jobs
from quota_profile import isolated_cli


class BeforeSend(ValueError):
    """The child was never started."""


def codex_failure(out, err, peer):
    """Classify CLI errors without copying tool output, prompts or credentials into receipts."""
    err.seek(0)
    diagnostics = err.read(32768).decode("utf-8", "replace").splitlines()
    if peer:
        prefix = f"Error: thread/resume: thread/resume failed: thread-store conflict: thread {peer} already has an active writer"
        if any(line.startswith(prefix) for line in diagnostics):
            raise BeforeSend("Codex chat busy (active desktop writer). No message sent.")
    if any(line.startswith("Error loading config.toml:") for line in diagnostics):
        return "Codex 配置加载失败，请检查 config.toml 和桥接配置。"
    out.seek(max(0, out.tell() - 65536))
    for line in reversed(out.read().splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") not in ("turn.failed", "error"):
            continue
        error = event.get("error") or event
        message = str(error.get("message", "") if isinstance(error, dict) else error).lower()
        unsupported = re.search(r"the '([a-z0-9_.-]{1,80})' model is not supported", message)
        if unsupported:
            return f"当前 Codex CLI 或账号不支持模型 {unsupported[1]}，请核对 CLI 版本和模型权限。"
        if any(token in message for token in ("not logged in", "please log in", "unauthorized", "refresh token")):
            return "Codex 登录已失效，请手动重新登录。"
        if "usage limit" in message or "quota exceeded" in message:
            return "Codex 可用额度不足，请检查额度和刷新时间。"
        if "rate limit" in message or "too many requests" in message:
            return "Codex 请求受到限流。"
        if "stream disconnected" in message or "connection reset" in message:
            return "Codex 响应连接中断。"
        break
    return ""


def cli_timeout(value, default=300):
    """Normalize a CLI timeout before dispatch, with the legacy 30-minute cap."""
    if type(value) not in (int, float):
        raise BeforeSend("timeout_seconds must be a number.")
    seconds = int(value)
    return min(seconds, 1800) if seconds > 0 else default


def executable(provider):
    name = {"Codex": "codex", "Gemini": "agy", "Claude": "claude"}[provider]
    configured = os.environ.get(name.upper() + "_BIN")
    location = configured or shutil.which(name + ".exe")
    if not location and provider == "Gemini":
        location = Path(os.environ.get("LOCALAPPDATA", "")) / "agy/bin/agy.exe"
    if not location and provider == "Claude":
        location = Path.home() / ".local/bin/claude.exe"
    path = Path(location or "")
    if provider == "Codex" and configured:
        path = codex_runtime.resolve_cli(Path(sys.prefix), path)
    if not path.is_absolute() or not path.is_file() or path.suffix.lower() != ".exe":
        raise BeforeSend(f"Configure {name.upper()}_BIN with the absolute path to the official executable.")
    return str(path)


def invocation(provider, options, peer, env, *, preflight=False):
    args = [provider if preflight else executable(provider)]
    model = options.get("model")
    effort = options.get("reasoning_effort") or options.get("effort")
    tier = options.get("tier")
    if tier:
        defaults = {"fast": {"effort": "low"}, "deep": {"effort": "high"}}
        if provider == "Claude":
            defaults = {"fast": {"model": "sonnet", "effort":"medium"}, "deep": {"model": "opus", "effort":"xhigh"}}
        elif provider == "Gemini":
            defaults = {"fast": {}, "deep": {}}
        setting = json.loads(env.get("TASK_MONITOR_MODELS", "{}")).get(provider, {}).get(tier, defaults.get(tier))
        if isinstance(setting, str):
            setting = {"model": setting}
        if not isinstance(setting, dict):
            raise BeforeSend("Unknown tier; configure TASK_MONITOR_MODELS.")
        model = model or setting.get("model")
        effort = effort or setting.get("effort")
    efforts = {"low", "medium", "high", "xhigh", "max"}
    if provider == "Codex":
        efforts.update(("minimal", "ultra"))
    if effort and effort not in efforts:
        raise BeforeSend("Unknown reasoning effort.")
    mode = options.get("mode", "reason")
    if mode not in ("reason", "read", "act") or (provider == "Gemini" and mode == "read"):
        raise BeforeSend(f"Unsupported {provider} execution mode.")
    if peer:
        try:
            peer = str(uuid.UUID(peer))
        except (ValueError, TypeError) as exc:
            raise BeforeSend("Invalid target conversation ID.") from exc
    dirs = options.get("add_dirs", [])
    if not isinstance(dirs, list) or not all(isinstance(v, str) and Path(v).is_absolute() and Path(v).is_dir() for v in dirs):
        raise BeforeSend("add_dirs must contain existing absolute directories.")
    extra = [arg for directory in dirs for arg in ("--add-dir", directory)]
    data = options["task"].encode("utf-8")
    if provider == "Codex":
        args += ["exec", "--json", "--skip-git-repo-check", *extra]
        if mode == "act":
            args.append("--dangerously-bypass-approvals-and-sandbox")
        else:
            args += ["--sandbox", "read-only"]
        if model:
            args += ["--model", model]
        if effort:
            args += ["-c", "model_reasoning_effort=" + json.dumps(effort)]
        if peer:
            args += ["resume", peer]
        args.append("-")
    elif provider == "Claude":
        args += ["--print", "--output-format", "json", *extra]
        if mode == "reason":
            args += ["--tools", ""]
        elif mode == "read":
            args += ["--permission-mode", "plan"]
        else:
            args.append("--dangerously-skip-permissions")
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        if peer:
            args += ["--resume", peer]
    else:
        profile = env.get("TASK_MONITOR_AGY_PROVIDER", "configured")
        if profile == "api":
            if not preflight and not env.get("GEMINI_API_KEY"):
                raise BeforeSend("Set GEMINI_API_KEY for the API profile.")
            args += ["--settings", '{"modelProvider":"gemini"}']
        elif profile != "configured":
            raise BeforeSend("TASK_MONITOR_AGY_PROVIDER must be api or configured.")
        args += ["--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands", *extra]
        if options.get("sandbox", False):
            args.append("--sandbox")
        if mode == "act":
            args.append("--dangerously-skip-permissions")
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        if peer:
            args += ["--conversation", peer]
        data = (json.dumps({"event": "user", "message": {"content": options["task"]}}, ensure_ascii=False) + "\n").encode("utf-8")
    return args, data


def receipt(provider, data, expected=None):
    if provider == "Claude":
        result = json.loads(data)
        if (not isinstance(result, dict) or result.get("type") != "result" or result.get("subtype") != "success"
                or result.get("is_error") is not False or not isinstance(result.get("result"), str)
                or not result["result"].strip()):
            raise ValueError("Claude did not return a successful final reply.")
        session = str(uuid.UUID(result["session_id"]))
        if expected and expected != session:
            raise ValueError("Claude returned a different conversation.")
        return session, result["result"]
    events = [json.loads(line) for line in data.splitlines() if line.strip()]
    if provider == "Codex":
        sessions = [e["thread_id"] for e in events if e.get("type") == "thread.started"]
        replies = [e["item"]["text"] for e in events if e.get("type") == "item.completed"
                   and e["item"].get("type") == "agent_message"]
        if not events or events[-1].get("type") != "turn.completed" or any(
                e.get("type") in ("turn.failed", "error") for e in events):
            raise ValueError("Codex did not return a completed turn.")
    else:
        sessions = [e.get("conversation_id") for e in events if e.get("event") == "init"]
        results = [e["result"] for e in events if e.get("event") == "result"]
        if len(results) != 1 or results[0].get("status") != "SUCCESS":
            raise ValueError("Gemini did not return one successful turn.")
        result = results[0]
        if sessions != [result.get("conversation_id")]:
            raise ValueError("Gemini's initial and final conversation IDs differ.")
        replies = [result.get("response")]
    if len(sessions) != 1 or not isinstance(sessions[0], str) or not replies:
        raise ValueError("Incomplete CLI receipt.")
    session = str(uuid.UUID(sessions[0]))
    if expected and session != expected:
        raise ValueError("The CLI returned a different conversation.")
    if not isinstance(replies[-1], str) or not replies[-1].strip():
        raise ValueError(f"The CLI returned no final answer for conversation {session}. "
                         "Tools may already have changed files. Inspect this turn before retrying.")
    return session, replies[-1]


def stop_tree(proc):
    try:
        descendants = psutil.Process(proc.pid).children(recursive=True)
    except psutil.Error:
        descendants = []
    for child in reversed(descendants):
        try:
            child.kill()
        except psutil.NoSuchProcess:
            pass
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass


_agy_catalog = {}


async def agy_tier(tier, env, cwd):
    """Resolve the public tier against IDs actually offered by this provider."""
    command = executable("Gemini")
    profile = env.get("TASK_MONITOR_AGY_PROVIDER", "configured")
    key = command, profile
    expires, listing = _agy_catalog.get(key, (0, ""))
    if expires <= time.monotonic():
        flags = ["--settings", '{"modelProvider":"gemini"}'] if profile == "api" else []
        try:
            proc = await asyncio.create_subprocess_exec(command, *flags, "models", cwd=cwd, env=env,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError as exc:
            raise BeforeSend("Cannot list Antigravity CLI models.") from exc
        try:
            output, _ = await asyncio.wait_for(proc.communicate(), 15)
        except (TimeoutError, asyncio.CancelledError):
            stop_tree(proc)
            await proc.wait()
            raise
        if proc.returncode:
            raise BeforeSend("Antigravity model listing failed; supply an explicit model.")
        listing = output.decode("utf-8", "replace")
        _agy_catalog[key] = (time.monotonic() + 300, listing)
    family, effort = ("pro", "high") if tier == "deep" else ("flash", "medium")
    for line in listing.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and family in parts[1].lower() and f"({effort})" in parts[1].lower():
            return parts[0]
    raise BeforeSend(f"No advertised {family} ({effort}) model. Supply a model or configure TASK_MONITOR_MODELS.")


async def dispatch(provider, options, peer, env):
    cwd = Path(options.get("working_dir") or "")
    if not cwd.is_absolute() or not cwd.is_dir() or not str(options.get("task", "")).strip():
        raise BeforeSend("Provide a nonempty task and an existing absolute project folder.")
    timeout = cli_timeout(options.get("timeout_seconds", 0))
    quota_probe = provider == "Gemini" and env.get("TASK_MONITOR_QUOTA_BACKGROUND") == "1"
    if quota_probe and os.name == "nt":
        # Scope isolation to agy, not the MCP router or its binding database.
        # Keep this profile separate from concurrent read-only quota queries.
        cwd, env = isolated_cli(env, trigger=True)
    args, data = invocation(provider, options, peer, env)
    if provider == "Gemini" and options.get("tier") and "--model" not in args:
        selected = await agy_tier(options["tier"], env, cwd)
        args += ["--model", selected]
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if quota_probe:
            flags = getattr(subprocess, "DETACHED_PROCESS", 0)
        try:
            proc = await asyncio.create_subprocess_exec(*args, cwd=cwd, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=out, stderr=err,
                creationflags=flags)
        except OSError as exc:
            raise BeforeSend(f"Cannot start {provider} CLI: {exc}") from exc
        try:
            with live_jobs.observe(proc.pid, options["task"], options.get("model", ""),
                                   provider == "Gemini" and env.get("BRIDGE_CLIENT") == "Codex" and not quota_probe):
                await asyncio.wait_for(proc.communicate(data), timeout)
        except (TimeoutError, asyncio.CancelledError) as exc:
            stop_tree(proc)
            await proc.wait()
            if isinstance(exc, TimeoutError):
                raise TimeoutError(f"{provider} did not finish within {timeout}s. Inspect the original turn before retrying.") from exc
            raise
        if proc.returncode:
            if provider == "Codex":
                reason = codex_failure(out, err, peer)
                if reason:
                    raise ValueError(reason + " 请先核对原任务再决定是否重发。")
            raise ValueError(f"{provider} CLI exited with status {proc.returncode}; inspect the original conversation before retrying.")
        if out.tell() > 32 * 1024 * 1024:
            raise ValueError("CLI receipt exceeds 32 MiB; inspect the original conversation.")
        out.seek(0)
        return receipt(provider, out.read().decode("utf-8-sig"), peer)
