"""Short-lived records of CLI children launched by this bridge."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import uuid

import psutil


def directory():
    return Path(os.environ.get("AGENT_BRIDGE_BINDINGS_DIR") or Path(os.environ["APPDATA"]) / "TaskMonitorBridge") / "live"


@contextmanager
def observe(pid, task, model, enabled):
    record = None
    tmp = None
    if enabled:
        try:
            started = psutil.Process(pid).create_time()
            root = directory()
            root.mkdir(parents=True, exist_ok=True)
            record = root / (str(uuid.uuid4()) + ".json")
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, delete=False) as f:
                tmp = Path(f.name)
                json.dump([pid, started, task, model], f)
            tmp.replace(record)
        except (OSError, psutil.Error):
            pass
    try:
        yield
    finally:
        for path in (tmp, record):
            if path:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass


def agy_jobs():
    rows = []
    for path in directory().glob("*.json"):
        try:
            pid, started, task, model = json.loads(path.read_bytes())
            if psutil.Process(pid).create_time() == started:
                rows.append((path.stem, started, task, model))
            else:
                path.unlink(missing_ok=True)
        except psutil.NoSuchProcess:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        except (OSError, ValueError, TypeError, psutil.AccessDenied):
            continue
    return rows
