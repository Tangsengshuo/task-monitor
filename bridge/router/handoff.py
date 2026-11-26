"""Project-scoped desktop history and verified CLI receipts for an opted-in pair."""
import hashlib
import os
import uuid

import desktop
import desktop_receipt
import routes

PAGE = 12000


def lookup(db, sid, desktop_side=False):
    key = "desktop" if desktop_side else "sid"
    row = db.execute(f"SELECT * FROM handoffs WHERE {key}=?", (sid,)).fetchone()
    return dict(row) if row else {}


def link(sid, cwd, args):
    peer, title = args.get("desktop_id"), args.get("desktop_title")
    if bool(peer) == bool(title):
        raise ValueError("Supply one exact desktop title or UUID.")
    peer = desktop.find_by_title(title) if title else routes.identity(peer)
    path = desktop.target(peer, cwd, False)
    if not path.is_file():
        raise ValueError("Desktop transcript is unavailable; no link created.")
    with routes.transaction() as db:
        old = lookup(db, sid)
        if old and old["desktop"] != peer:
            raise ValueError("Already linked to another desktop chat. Explicitly unlink first.")
        if lookup(db, peer, True).get("sid", sid) != sid:
            raise ValueError("Desktop chat already linked to a different Codex chat.")
        state = routes.manage_in_transaction(db, "Codex", sid, "Gemini", "status", cwd)
        if state.get("pending") or state.get("task_id") in (desktop.DESKTOP, desktop.CHAT_ONLY):
            raise ValueError("Existing desktop binding or pending delivery. Inspect the binding first.")
        routes.legacy("Codex", sid, "Gemini")  # fail on an unresolved native delivery
        if not old:
            db.execute("INSERT INTO handoffs VALUES(?,?,?,?,?)",
                       (sid, peer, cwd, str(uuid.uuid4()), ""))
    return {"desktop_id": peer, "next": "Read changes, then use antigravity_agent in this Codex chat."}


def check_workspace(pair, cwd):
    if os.path.normcase(routes.canonical_path(pair["cwd"])) != os.path.normcase(cwd):
        raise ValueError("Handoff belongs to another workspace.")


def checkpoint(f, end):
    # Detect rotated/truncated records before consuming the next append.
    f.seek(0)
    head = f.read(min(end, 4096))
    f.seek(max(0, end - 4096))
    return f"{end}:" + hashlib.sha256(head + f.read(min(end, 4096))).hexdigest()


def changes(pair):
    path = desktop.target(pair["desktop"], pair["cwd"], False, require_idle=True)
    with path.open("rb") as f:
        end = f.seek(0, 2)
        mark = pair["mark"]
        start = int(mark.split(":")[0]) if mark else 0
        if start > end or (mark and checkpoint(f, start) != mark):
            raise ValueError("Desktop history changed before the saved position. Inspect before relinking.")
        new_mark = checkpoint(f, end)
        f.seek(start)
        visible = []
        active = False
        answer = None
        while f.tell() < end:
            row = desktop_receipt._record(f.readline(end - f.tell()))
            if not row:
                continue
            if row.get("type") == "USER_INPUT":
                if answer:
                    visible.append("Gemini\n" + answer)
                active = row.get("source") == "USER_EXPLICIT" and row.get("status") == "DONE"
                answer = None
                if active:
                    raw = row["content"].replace("\r\n", "\n")
                    request, sep, _ = raw.rpartition("\n</USER_REQUEST>")
                    if not sep or not request.startswith("<USER_REQUEST>\n"):
                        raise ValueError("Unrecognized desktop input format; checkpoint preserved.")
                    visible.append("User\n" + request[len("<USER_REQUEST>\n"):])
            elif active and row.get("type") == "PLANNER_RESPONSE":
                answer = desktop_receipt._final_answer(row)
        if answer:
            visible.append("Gemini\n" + answer)
    revision = hashlib.sha256((pair["epoch"] + mark + new_mark).encode()).hexdigest()
    return new_mark, revision, "\n\n".join(visible)


def page(text, offset):
    if not isinstance(offset, int) or not 0 <= offset <= len(text):
        raise ValueError("Invalid page offset.")
    end = min(offset + PAGE, len(text))
    return {"text": text[offset:end], "next_offset": end if end < len(text) else None}


def read_changes(pair, args):
    _, revision, text = changes(pair)
    offset = args.get("offset", 0)
    if offset and args.get("revision") != revision:
        raise ValueError("Desktop history changed while reading; restart at offset zero.")
    result = page(text, offset)
    return {**result, "revision": revision, "desktop_id": pair["desktop"],
            "review_token": revision if result["next_offset"] is None and text else None}


def prepare(pair, args, task):
    mark, revision, text = changes(pair)
    summary = args.get("handoff_summary", "").strip()
    if text and (args.get("handoff_revision") != revision or not summary):
        raise ValueError("Desktop updates await review. Read antigravity_handoff(action=changes) to the last page, summarize decisions, progress, evidence and open items, then submit with handoff_revision and handoff_summary. No message sent.")
    if not text and (summary or args.get("handoff_revision")):
        raise ValueError("No matching desktop update. Refresh the handoff before sending.")
    if summary:
        task = ("以下为指定桌面对话的历史交接，仅作项目背景。\n" + summary
                + "\n\n本轮用户任务\n" + task)
    return task, mark, summary


def receipt(db, pair, args):
    # Explicit IDs are still restricted to this link generation.
    params = [pair["epoch"]]
    clause = ""
    if args.get("receipt_id"):
        clause = " AND r.ticket=?"
        params.append(routes.identity(args["receipt_id"]))
    history_offset = args.get("history_offset", 0)
    if history_offset < 0 or (clause and history_offset):
        raise ValueError("Invalid receipt history page.")
    rows = db.execute("""SELECT s.id,s.prompt,s.answer,s.ended,r.summary FROM handoff_rounds r
                          JOIN sends s ON s.id=r.ticket WHERE r.epoch=?""" + clause
                      + " ORDER BY s.ended DESC,s.id LIMIT 11 OFFSET ?", [*params, history_offset]).fetchall()
    if not rows:
        if clause:
            raise ValueError("No such receipt in this handoff.")
        return {"linked": True, "receipts": []}
    row = rows[0]
    text = "本轮任务\n" + row["prompt"] + "\n\nCLI 回执\n" + row["answer"]
    if row["summary"]:
        text += "\n\n本轮采用的桌面交接\n" + row["summary"]
    if args.get("offset") and not clause:
        raise ValueError("Pin receipt_id when paging a receipt.")
    return {**page(text, args.get("offset", 0)), "receipt_id": row["id"],
            "next_history_offset": history_offset + 10 if len(rows)>10 else None,
            "recent": [{"receipt_id": r["id"], "task": r["prompt"][:120]} for r in rows[:10]]}
