"""Exercise both official Windows CLIs through MCP using a local model fixture."""
import asyncio
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import tomllib
import time
from unittest.mock import patch
from threading import Thread
import uuid

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


ROOT = Path(__file__).resolve().parents[1]
ANSWER = "local-bridge-check"


class ModelHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        if "delayed delivery test" in json.dumps(request) and self.path.split("?")[0].endswith("/responses"):
            self.server.delayed_calls += 1
            time.sleep(3)
        if self.path.split("?")[0].endswith("/messages"):
            self.server.providers.add("Claude")
            message = {"id":"msg_local","type":"message","role":"assistant","model":"fixture",
                       "content":[{"type":"text","text":ANSWER}],"stop_reason":"end_turn","stop_sequence":None,
                       "usage":{"input_tokens":8,"output_tokens":4}}
            self.send_response(200)
            if request.get("stream"):
                self.send_header("Content-Type", "text/event-stream")
                events = [("message_start", {"message":{**message,"content":[],"stop_reason":None}}),
                          ("content_block_start", {"index":0,"content_block":{"type":"text","text":""}}),
                          ("content_block_delta", {"index":0,"delta":{"type":"text_delta","text":ANSWER}}),
                          ("content_block_stop", {"index":0}),
                          ("message_delta", {"delta":{"stop_reason":"end_turn","stop_sequence":None},
                                             "usage":{"output_tokens":4}}), ("message_stop", {})]
                body = "".join(f"event: {kind}\ndata: {json.dumps({'type':kind, **fields})}\n\n"
                               for kind,fields in events)
            else:
                self.send_header("Content-Type","application/json")
                body = json.dumps(message)
            self.end_headers()
            self.wfile.write(body.encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if self.path.split("?")[0].endswith("/responses"):
            self.server.providers.add("Codex")
            message = {"id":"msg_1", "type":"message", "role":"assistant", "status":"completed",
                       "content":[{"type":"output_text","text":ANSWER,"annotations":[]}]}
            response = {"id":"resp_1","object":"response","status":"completed","model":"fixture",
                        "output":[message],"usage":{"input_tokens":8,"output_tokens":4,"total_tokens":12}}
            events = [
                {"type":"response.created","response":{**response,"status":"in_progress","output":[]}},
                {"type":"response.output_item.added","output_index":0,"item":{**message,"status":"in_progress","content":[]}},
                {"type":"response.output_text.delta","item_id":"msg_1","output_index":0,"content_index":0,"delta":ANSWER},
                {"type":"response.output_item.done","output_index":0,"item":message},
                {"type":"response.completed","response":response},
            ]
            body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        elif "streamGenerateContent" in self.path:
            self.server.providers.add("Gemini")
            candidate = {"index":0,"content":{"role":"model","parts":[{"text":ANSWER}]},"finishReason":"STOP"}
            body = "data: " + json.dumps({"candidates":[candidate],
                    "usageMetadata":{"promptTokenCount":8,"candidatesTokenCount":4,"totalTokenCount":12}}) + "\n\n"
        else:
            raise AssertionError("Unexpected request to local model fixture")
        self.wfile.write(body.encode())


@asynccontextmanager
async def connection(env, entry):
    params = StdioServerParameters(command=entry["command"], args=entry["args"], env={**env, **entry["env"]})
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()
        yield session


async def deliver(session, tool, home, *, include_receipt=False, **args):
    result = await session.call_tool(tool, {"working_dir":str(home), "task":"Return the test value.",
                                     "timeout_seconds":45, "request_id":str(uuid.uuid4()), **args})
    if result.isError:
        raise RuntimeError(result.content[0].text)
    data = result.structuredContent
    if not data or result.content[0].text.strip().splitlines()[-1] != ANSWER:
        raise AssertionError("Incorrect final reply")
    peer = str(uuid.UUID(data["conversation_id"]))
    if include_receipt:
        return peer, str(uuid.UUID(data["bridge_delivery_id"]))
    return peer


async def exercise(home, server):
    origin = f"http://127.0.0.1:{server.server_port}"
    codex_home = home/".codex"
    codex_home.mkdir()
    (codex_home/"config.toml").write_text(
        'model="fixture"\nmodel_provider="loopback"\n[model_providers.loopback]\n'
        f'name="Test"\nwire_api="responses"\nbase_url="{origin}/v1"\nrequires_openai_auth=false\n',
        encoding="utf8")
    env = {key:os.environ[key] for key in ("PATH","SystemRoot","TEMP","TMP","WINDIR","COMSPEC","PATHEXT")
           if key in os.environ}
    env.update(USERPROFILE=str(home),HOME=str(home),CODEX_HOME=str(codex_home),
               APPDATA=str(home/"AppData/Roaming"),LOCALAPPDATA=str(home/"AppData/Local"),
               GEMINI_API_KEY="local-fixture",GOOGLE_GEMINI_BASE_URL=origin,
               HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1", NO_PROXY="localhost,127.0.0.1")
    has_claude = bool(os.environ.get("CLAUDE_BIN") or shutil.which("claude.exe"))
    if has_claude:
        env.update(CLAUDE_BIN=os.environ.get("CLAUDE_BIN") or shutil.which("claude.exe"),
                   ANTHROPIC_BASE_URL=origin, ANTHROPIC_API_KEY="local-fixture",
                   CLAUDE_CONFIG_DIR=str(home / ".claude"), CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                   CLAUDE_CODE_USE_POWERSHELL_TOOL="0", DISABLE_AUTOUPDATER="1")
    for key, name in (("CODEX_BIN","codex.exe"),("AGY_BIN","agy.exe")):
        path = os.environ.get(key) or shutil.which(name)
        if not path:
            raise RuntimeError(f"Configure {key} for the installed official CLI")
        env[key] = path
    settings = home / ".gemini/antigravity-cli/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"modelProvider":"gemini"}), encoding="utf-8")
    config = codex_home / "config.toml"
    agy_config = home / ".gemini/config/mcp_config.json"
    setup = await asyncio.create_subprocess_exec(
        sys.executable, str(ROOT / "configure_bridge.py"), "--codex-config", str(config),
        "--agy-config", str(agy_config), "--codex-bin", env["CODEX_BIN"], "--agy-bin", env["AGY_BIN"], "--agy-provider", "configured", env=env,
    )
    if await setup.wait():
        raise RuntimeError("Isolated registration failed")
    codex_entry = tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["agent-bridge"]
    gemini_entry = json.loads(agy_config.read_text(encoding="utf-8"))["mcpServers"]["agent-bridge"]
    sys.path.insert(0, str(ROOT))
    from monitor_binding_client import bridge_call
    origin_chat = str(uuid.uuid4())
    args = dict(source_session_id=origin_chat, task="delayed delivery test", working_dir=str(home),
                request_id=str(uuid.uuid4()), timeout_seconds=1)
    server.delayed_calls = 0
    async with connection(env, gemini_entry) as first:
        submission = await first.call_tool("codex_agent",args)
        assert not submission.isError, submission.content
        assert submission.structuredContent["status"] == "accepted"
        ticket = submission.structuredContent["bridge_delivery_id"]
    async with connection(env, gemini_entry) as second:
        replay = await second.call_tool("codex_agent",args)
        assert not replay.isError and replay.structuredContent["bridge_delivery_id"] == ticket
        wrong = await second.call_tool("codex_result",dict(source_session_id=str(uuid.uuid4()),delivery_id=ticket))
        assert wrong.isError
        for _ in range(120):
            reply = await second.call_tool("codex_result",dict(source_session_id=origin_chat,delivery_id=ticket))
            assert not reply.isError,reply.content
            if reply.structuredContent["status"] != "running":
                break
            await asyncio.sleep(.25)
        assert reply.structuredContent["status"] == "complete",reply.structuredContent
        assert reply.structuredContent["answer"] == ANSWER and server.delayed_calls == 1
    print("Verified background Codex reply across MCP disconnect, original caller and exactly one execution")
    async with connection(env, gemini_entry) as gemini, connection(env, codex_entry) as codex:
        caller = await deliver(gemini, "codex_agent", home, unbound=True)
        peer, receipt = await deliver(codex, "antigravity_agent", home, codex_thread_id=caller, include_receipt=True)
        if await deliver(codex, "antigravity_agent", home, codex_thread_id=caller) != peer:
            raise AssertionError("Gemini follow-up opened a new conversation")
        second_caller = await deliver(gemini, "codex_agent", home, unbound=True)
        second_peer = await deliver(codex, "antigravity_agent", home, codex_thread_id=second_caller)
        if second_peer == peer or await deliver(codex, "antigravity_agent", home, codex_thread_id=second_caller) != second_peer:
            raise AssertionError("Two Codex chats in the same project did not retain separate Gemini conversations")
        for _ in range(2):
            if await deliver(gemini, "codex_agent", home, source_session_id=peer) != caller:
                raise AssertionError("Reverse delivery missed its original Codex chat")
        # Open an independent, unbound conversation in the same project, then move
        # the route using the same local administration endpoint that the Tk page uses.
        other = await deliver(codex, "antigravity_agent", home, unbound=True)
        if other == peer:
            raise AssertionError("Fixture did not create a second target")
        inspect = dict(action="inspect", source="Codex", dest="Gemini", caller=caller, delivery_id=receipt)
        with patch.dict(os.environ, env, clear=True):
            before = bridge_call(inspect)
            if peer[-8:] not in before["history"] or before["expected"]["cli"] != peer:
                raise AssertionError("The original stored receipt did not identify the original target")
            options = bridge_call(dict(action="candidates", owner=caller, kind="cli"))
            if other not in {item["id"] for item in options["items"]}:
                raise AssertionError("New CLI chat missing from the project candidates")
            result = bridge_call(dict(action="change", owner=caller, kind="cli", target=other,
                                      expected=before["expected"]))
            after = bridge_call(inspect)
            if not result["saved"] or after["expected"]["cli"] != other or after["history"] != before["history"]:
                raise AssertionError("Edited binding or historical receipt did not match")
        if await deliver(codex, "antigravity_agent", home, codex_thread_id=caller) != other:
            raise AssertionError("Delivery after the edit missed the selected conversation")
        jobs = [{"agent":"codex_agent","task":"Return the test value.","working_dir":str(home)},
                {"agent":"antigravity_agent","task":"Return the test value.","working_dir":str(home)}]
        if has_claude:
            jobs.append({"agent":"claude_agent","task":"Return the test value.","working_dir":str(home)})
        batch = await codex.call_tool("parallel_agents", {"jobs":jobs, "max_concurrency":2})
        text = batch.content[0].text
        if batch.isError or ", 0 reported error(s)." not in text.splitlines()[0] or text.count(ANSWER) != len(jobs):
            raise AssertionError("Parallel delivery failed: " + text[:1200])
        print("Verified parallel tools: " + ", ".join(j["agent"] for j in jobs))
        dsh_entry = {**codex_entry, "env":{**codex_entry["env"], "BRIDGE_CLIENT":"DSH"}}
        async with connection(env, dsh_entry) as dsh:
            sid = "session-" + str(uuid.uuid4())
            target = await deliver(dsh, "codex_agent", home, source_session_id=sid)
            if await deliver(dsh, "codex_agent", home, source_session_id=sid) != target:
                raise AssertionError("DSH-originated follow-up missed the bound Codex chat")
            print("Verified DSH source registration and bound follow-up with a synthetic DSH session")
    if server.providers != ({"Codex","Gemini","Claude"} if has_claude else {"Codex","Gemini"}):
        raise AssertionError("Both model requests must reach the loopback service")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, ThreadingHTTPServer(("127.0.0.1",0), ModelHandler) as server:
        server.providers = set()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(exercise(Path(folder), server))
        finally:
            server.shutdown()
            thread.join()
    print("PASS: local model replies, bidirectional MCP, preserved history, binding changes, parallel jobs and DSH source")
