"""Read desktop DSH handoffs and their native per-turn events without model calls."""
import io
import json
import re
import time
from datetime import datetime
from functools import lru_cache
import zstandard
from opencode_subscription import dsh_home
from monitor_dispatch import decorate, progress, usage_for

@lru_cache(maxsize=512)
def document(path,mtime,size):
    return json.loads(path.read_text(encoding="utf-8-sig"))

def load(path, info=None):
    info = info or path.stat()
    return document(path,info.st_mtime_ns,info.st_size)

def written(blocks):
    return "\n".join(b["text"] for b in blocks or () if isinstance(b, dict)
                     and b.get("type") == "text" and isinstance(b.get("text"), str)).strip()

@lru_cache(maxsize=128)
def turns(path,mtime,size):
    result=[]
    current=None
    peer_calls = {}
    header = {}
    with path.open("rb") as f,zstandard.ZstdDecompressor().stream_reader(f,read_across_frames=True) as raw:
        for line in io.BufferedReader(raw):
            try:
                row=json.loads(line)
            except ValueError:
                continue  # A live journal can end in a partially flushed record.
            if not isinstance(row, dict) or not isinstance(row.get("data"), dict):
                continue
            if not isinstance(row.get("time", 0), (float, int)):
                continue
            typ=row.get("type");data=row.get("data",{});at=(row.get("time") or 0)/1000
            if typ=="user/message" and (data.get("source") or {}).get("kind")=="user":
                if current and current["status"]=="执行中":
                    status = "已由后续轮次接续"
                    current.update(status=status, updated=at, end=at)
                    current["events"].append(dict(time=at, text="同一 DSH 会话开始下一轮 · "+status))
                peer_calls = {}
                current=dict(rpc_id=data["source"].get("rpcId"), peer_calls=[], seq=row["seq"],prompt=written(data.get("content",[])),started=at,updated=at,end=0,
                    events=[dict(time=at,text="DSH 收到任务")],result="",reported_model="",status="执行中")
                current["metrics"]={**header,"calls":0}
                result.append(current)
            elif typ=="request/header":
                hdr=data.get("header") or {}
                header={"tool_count":len(hdr.get("tools") or [])}
                effort=(hdr.get("config") or {}).get("reasoningEffort")
                if effort:header["effort"]=effort
                if current:current["metrics"].update(header)
            elif current and typ=="assistant/message":
                usage_for(current["metrics"],data)
                m=data.get("message",{});source=m.get("source") or {}
                current["reported_model"]=current["metrics"].get("model") or source.get("model") or current["reported_model"]
                for b in m.get("content") or ():
                    if not isinstance(b, dict):
                        continue
                    if b.get("type")=="tool-call":
                        current["metrics"]["calls"]+=1
                        current["events"].append(dict(time=at,text="DSH 调用 "+b.get("name","工具")))
                        target = {"agent_bridge_codex_agent":"Codex","agent_bridge_antigravity_agent":"Gemini"}.get(b.get("name"))
                        args = b.get("arguments")
                        if target and isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except ValueError:
                                args = None
                        if target and b.get("id") and isinstance(args, dict) and isinstance(args.get("task"), str):
                            ref = dict(dest=target, prompt=args["task"], started=at)
                            peer_calls[b["id"]] = ref
                            current["peer_calls"].append(ref)
                answer=written(m.get("content",[]))
                if answer:current["result"]=answer
                current["updated"]=at
            elif current and typ=="tool/result":
                if not peer_calls:
                    continue
                for block in (data.get("message") or {}).get("content") or ():
                    if not isinstance(block, dict):
                        continue
                    ref = peer_calls.get(block.get("toolCallId"))
                    if not ref or block.get("isError"):
                        continue
                    text = written(block.get("content", []))
                    header, sep, _ = text.partition("\n\n")
                    if not sep or not header.startswith(("[codex_agent |", "[antigravity_agent |")):
                        continue
                    peer = re.search(r"(?m)^conversation_id=([a-f0-9-]{36})$", header)
                    ticket = re.search(r"(?m)^bridge_delivery_id=([a-f0-9-]{36})$", header)
                    ref.update(peer=peer[1] if peer else "", ticket=ticket[1] if ticket else "", end=at)
            elif current and typ=="turn/end":
                reason=(data.get("reason") or {}).get("kind","")
                status={"aborted":"已取消","error":"失败","failed":"失败"}.get(reason,"执行端已回复" if current["result"] else "已结束")
                current.update(status=status,updated=at,end=at,end_seq=row["seq"])
                current["events"].append(dict(time=at,text="DSH · "+status))
    return result

_locations = {}

def locate(home,sid):
    key = (home,sid)
    saved, retry = _locations.get(key,(None,0))
    now = time.monotonic()
    if saved is not None:
        try:
            return saved, saved.stat()
        except FileNotFoundError:
            pass
    if saved is None and retry>now:
        return None, None
    found = next((home/"sessions").glob("*/"+sid+"/session.v3.jsonl.zstd"),None)
    if len(_locations)>=600 and key not in _locations:
        _locations.pop(next(iter(_locations)))
    _locations[key] = found, now+3
    return found, found.stat() if found else None

def rows(cutoff,origins=None,received=None):
    home=dsh_home()
    if home is None:
        return []
    origins=origins or {}
    received=received or {}
    recent_receipts={key[0] for key,stamp in received.items() if stamp >= cutoff}
    records=[]
    for path in (home/"codex-bridge/tasks").glob("*.json"):
        try:
            info = path.stat()
            t = load(path, info)
            sid, task_id = t["session_id"], t["task_id"]
            log, log_info = locate(home,sid)
            if task_id not in recent_receipts and info.st_mtime < cutoff and (not log_info or log_info.st_mtime < cutoff):
                continue
            parts = turns(log, log_info.st_mtime_ns, log_info.st_size) if log else []
            at=datetime.fromisoformat(t["created_at"]).timestamp()
            parts=parts or [dict(seq=0,prompt="",started=at,updated=at,end=0,events=[],result="",reported_model="",status="已派出" if t.get("status")=="accepted" else "状态待确认")]
            for i,part in enumerate(parts):
                seen=received.get((task_id,part.get("end_seq")),0)
                metrics=decorate(part,t)
                reviewed=metrics.get("review_time",0)
                if max(part["updated"],seen,reviewed)<cutoff:continue
                orig=origins.get(task_id) or t.get("source_client") or "Codex"
                prompt=part["prompt"]
                if i==0:
                    handoff=path.parent/"handoffs"/(task_id+".json")
                    prompt=load(handoff).get("prompt",prompt) if handoff.exists() else prompt
                elif "继续原授权范围、Codex 方案与验收条件。" in prompt:
                    _, marker, following = prompt.partition("[CODEX_HANDOFF]。\n\n")
                    if marker:
                        prompt = following
                status=part["status"]
                events=list(part["events"])
                if status=="执行端已回复" and seen>=part["end"]:
                    status="已返回发起端"
                    events.append(dict(time=seen,text=orig+" 已读取 DSH 回执"))
                if reviewed:
                    events.append(dict(time=reviewed,text=orig+" · "+metrics["review"]))
                if metrics.get("review") in ("需接管","验收通过","已接管","需返工"):
                    status=metrics["review"]
                elif metrics.get("review")=="待验收":
                    status="待验收"
                rpc = part.get("rpc_id")
                ticket = task_id.removeprefix("bridge-") if rpc and rpc == t.get("prompt_request_id") else rpc
                records.append({**part,"updated":max(part["updated"],seen),"delivery_id":ticket,"dsh_initial":bool(rpc and rpc==t.get("prompt_request_id")),"dsh_task_id":task_id,"status":status,"events":events,"id":f"DSH/{sid}/{part['seq']}","direction":orig+" → DSH",
                    "prompt":prompt,"title":" ".join((prompt or t["title"]).split())[:90],"requested_model":"",
                    "target":"dsh_agent","cwd":t["workspace"],"index":0,"parallel":False,"timeout":0,"child_id":sid,
                    "dispatch":metrics,"activity":progress(metrics)})
        except (KeyError,OSError,ValueError,TypeError,AttributeError,EOFError,zstandard.ZstdError):
            continue
    return records
