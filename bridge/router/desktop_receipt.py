"""Read-only receipt correlation for delivered Antigravity desktop chats.

The caller takes a baseline with :func:`cursor` on the conversation transcript
*before* dispatching a task, then polls the same caller-supplied path.  Only the
real ``USER_INPUT`` written for this dispatch and the turn's final ``DONE``
``PLANNER_RESPONSE`` are trusted; history, private thinking and intermediate
tool responses are never attributed to this delivery.

The transcript format is JSONL::

    {"type":"USER_INPUT","source":"USER_EXPLICIT","status":"DONE",
     "content":"<USER_REQUEST>\\n<task>\\n</USER_REQUEST>"}
    {"type":"PLANNER_RESPONSE","source":"MODEL","status":"DONE",
     "content":"<answer>","model":"...","tool_calls":[]}

This module only reads bytes from that file.  It never opens a chat, starts a
process, writes anything or looks at the working directory.  All integrity
failures (wrong task, another user turn, truncated or replaced log, malformed
records) raise :class:`ValueError` instead of guessing.
"""
import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

__all__ = ['Baseline', 'cursor', 'poll']

_HEAD = 4096
_OPEN = '<USER_REQUEST>\n'
_CLOSE = '\n</USER_REQUEST>'
_METADATA = '\n<ADDITIONAL_METADATA>'


def _digest(data):
    return sha256(data).digest()


@dataclass(frozen=True, slots=True)
class Baseline:
    """Opaque transcript snapshot taken before a dispatch."""

    offset: int           # bytes already present; polling only reads after it
    head_len: int         # length of the prefix fingerprint
    head_sha: bytes
    tail_len: int         # bytes just before the offset, to catch rewrites
    tail_sha: bytes
    line_start: bool      # the file ended exactly on a line boundary
    existed: bool         # the transcript existed when the snapshot was taken


def cursor(path: Path) -> Baseline:
    """Snapshot the end of ``path``; a missing transcript is a valid empty one."""
    target = Path(path)
    try:
        with target.open('rb') as handle:
            size = handle.seek(0, 2)
            head_len = min(size, _HEAD)
            handle.seek(0)
            head = handle.read(head_len)
            tail_len = min(size, _HEAD)
            handle.seek(size - tail_len)
            tail = handle.read(tail_len)
            line_start = True
            if size:
                handle.seek(size - 1)
                line_start = handle.read(1) == b'\n'
    except FileNotFoundError:
        return Baseline(0, 0, _digest(b''), 0, _digest(b''), True, False)
    return Baseline(size, head_len, _digest(head), tail_len, _digest(tail), line_start, True)


def _request(prompt):
    task = '' if prompt is None else str(prompt)
    task = task.replace('\r\n', '\n').replace('\r', '\n')
    return _OPEN + task + _CLOSE


def _is_task(content, expected):
    """The new user turn must carry exactly this task (plus desktop metadata)."""
    if not isinstance(content, str):
        return False
    content = content.replace('\r\n', '\n').replace('\r', '\n')
    return content == expected or content.startswith(expected + _METADATA)


def _final_answer(record):
    "Return the turn's final answer, or None for thinking/tool/intermediate rows."
    if record.get('status') != 'DONE':
        return None
    if record.get('source') not in (None, '', 'MODEL'):
        return None
    if record.get('tool_calls'):
        return None
    content = record.get('content')
    if not isinstance(content, str) or not content.strip():
        return None
    return content


def _record(raw, allow_partial=False):
    text = raw.rstrip(b'\r').strip()
    if not text:
        return None
    try:
        line = text.decode('utf-8')
    except UnicodeDecodeError:
        if allow_partial:
            return None
        raise ValueError('transcript line is not valid UTF-8') from None
    try:
        value = json.loads(line)
    except (ValueError, TypeError):
        if allow_partial:
            return None
        raise ValueError('transcript line is not valid JSON') from None
    if not isinstance(value, dict):
        if allow_partial:
            return None
        raise ValueError('transcript line is not a JSON object')
    return value


def _records(chunk, line_start):
    """Yield complete JSONL objects appended after the baseline.

    A trailing fragment without a newline is ignored unless it already parses as
    a complete object.  When the baseline sat inside a line, the first segment is
    the remainder of that pre-baseline line and is skipped.
    """
    if not chunk:
        return
    lines = chunk.split(b'\n')
    trailing = b''
    if chunk.endswith(b'\n'):
        lines.pop()
    else:
        trailing = lines.pop()
    if not line_start:
        if not lines:
            return
        lines.pop(0)
    for raw in lines:
        record = _record(raw)
        if record is not None:
            yield record
    if trailing:
        record = _record(trailing, allow_partial=True)
        if record is not None:
            yield record


def poll(path: Path, baseline: Baseline, prompt: str) -> dict | None:
    """Return ``None`` while the turn runs, or ``{'answer', 'model'}`` once done.

    Raises ``ValueError`` when the log no longer matches the baseline (truncated,
    replaced or deleted), when the first new user turn is not exactly ``prompt``,
    or when another user turn arrives before the final answer.
    """
    if not isinstance(baseline, Baseline):
        raise ValueError('invalid baseline; take it with cursor() before dispatch')
    target = Path(path)
    expected = _request(prompt)
    try:
        with target.open('rb') as handle:
            size = handle.seek(0, 2)
            if size < baseline.offset:
                raise ValueError('transcript was truncated under the baseline')
            if baseline.existed:
                if size < baseline.head_len:
                    raise ValueError('transcript was truncated under the baseline')
                handle.seek(0)
                if _digest(handle.read(baseline.head_len)) != baseline.head_sha:
                    raise ValueError('transcript was replaced under the baseline')
                if baseline.tail_len:
                    handle.seek(baseline.offset - baseline.tail_len)
                    if _digest(handle.read(baseline.tail_len)) != baseline.tail_sha:
                        raise ValueError('transcript was replaced under the baseline')
            handle.seek(baseline.offset)
            chunk = handle.read()
    except FileNotFoundError:
        if baseline.existed:
            raise ValueError('transcript disappeared under the baseline') from None
        return None

    matched = False
    candidate = None
    for record in _records(chunk, baseline.line_start):
        kind = record.get('type')
        if kind == 'USER_INPUT':
            if not matched:
                if record.get('source') != 'USER_EXPLICIT' or record.get('status') != 'DONE':
                    raise ValueError('the new user turn is not an explicit completed desktop input')
                if not _is_task(record.get('content'), expected):
                    raise ValueError('the first new user input is not this exact task')
                matched = True
                continue
            # The turn's reply must already be settled before a later user turn.
            if candidate is not None:
                return candidate
            raise ValueError('another user turn arrived before the reply')
        elif kind == 'PLANNER_RESPONSE' and matched:
            # A later planner step means the previous text was not the final one.
            candidate = None
            answer = _final_answer(record)
            if answer is not None:
                candidate = {'answer': answer, 'model': record.get('model') or ''}
    return candidate
