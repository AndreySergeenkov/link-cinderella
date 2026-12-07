"""Passively record the inputs and replies of the audit adapters."""
from __future__ import annotations

import atexit
import inspect
import json
import os
from datetime import datetime, timezone
from functools import cache, wraps
from pathlib import Path
from queue import Full, Queue
from threading import Thread
from time import perf_counter
from uuid import uuid4


MODE_FILE = "audit-journal-mode.txt"


@cache
def enabled() -> bool:
    try:
        return Path(__file__).with_name(MODE_FILE).read_text(encoding="ascii").strip() == "on"
    except OSError:
        return False


@cache
def _writer():
    queue = Queue(maxsize=256)

    def write():
        try:
            path = Path(os.environ.get("LINK_CINDERELLA_JOURNAL_DIR") or Path.home() / ".link-cinderella-journal")
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            name = path / f"audit-{os.getpid()}-{uuid4().hex[:8]}.jsonl"
            fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                while (event := queue.get()) is not None:
                    file.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
                    file.flush()
        except (OSError, ValueError, TypeError):
            return

    worker = Thread(target=write, name="link-cinderella-audit-journal", daemon=True)
    worker.start()

    def close():
        try:
            queue.put(None, timeout=0.25)
        except Full:
            return
        worker.join(timeout=1)

    atexit.register(close)
    return queue


def record(interface: str, event: str, **fields) -> None:
    if enabled():
        try:
            _writer().put_nowait({
                "at": datetime.now(timezone.utc).isoformat(),
                "interface": interface, "event": event, **fields,
            })
        except (Full, OSError, RuntimeError):
            pass


def observe_tool(function):
    if not enabled():
        return function

    signature = inspect.signature(function)

    def start(args, kwargs):
        call = uuid4().hex
        record("mcp", "call", call=call, tool=function.__name__,
               arguments=signature.bind(*args, **kwargs).arguments)
        return call, perf_counter()

    def reply(call, started, result):
        record("mcp", "reply", call=call, tool=function.__name__, result=result,
               elapsed_seconds=round(perf_counter() - started, 3))
        return result

    def error(call, started, exc):
        record("mcp", "error", call=call, tool=function.__name__, error=str(exc),
               elapsed_seconds=round(perf_counter() - started, 3))

    if inspect.iscoroutinefunction(function):
        @wraps(function)
        async def observed(*args, **kwargs):
            call, started = start(args, kwargs)
            try:
                return reply(call, started, await function(*args, **kwargs))
            except Exception as exc:
                error(call, started, exc)
                raise
    else:
        @wraps(function)
        def observed(*args, **kwargs):
            call, started = start(args, kwargs)
            try:
                return reply(call, started, function(*args, **kwargs))
            except Exception as exc:
                error(call, started, exc)
                raise
    return observed
