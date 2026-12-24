"""Per-hop timing tap loaded into bench subprocesses via PYTHONPATH (no product edits).

Active only when ``HOPS_TAP_DIR`` is set. Appends JSON lines to
``$HOPS_TAP_DIR/<role>-<pid>.jsonl`` with ``time.time_ns()`` stamps (one clock
for every process on the box). Hooks, each installed right after its module
loads so ``from x import y`` importers bind the wrapped object:

- ``fastapi.FastAPI.__call__``: inbound HTTP (server routes; runner routes over
  the tunnel) -> start, response-start, end.
- ``httpx.AsyncClient.send``: outbound HTTP (server->runner over the tunnel,
  runner->mock LLM, runner->server callbacks) with the first omnigent caller.
- ``sqlalchemy`` cursor execute: every DB statement (verb, table, duration,
  omnigent caller).
- ``omnigent.runtime.session_stream.publish``: server fan-out to SSE subscribers.
- ``omnigent.runner.bounded_queue.bounded_put``: runner event publish.
- ``ws_tunnel.frames.encode_frame``/``decode_frame``: tunnel frames.
- ``asyncio.sleep``: every positive sleep issued from omnigent code.
"""

from __future__ import annotations

import os
import sys

_TAP_DIR = os.environ.get("HOPS_TAP_DIR")

if _TAP_DIR:
    import asyncio
    import importlib.abc
    import json
    import re
    import threading
    import time

    _ROLE = os.environ.get("HOPS_ROLE", "proc")
    _lock = threading.Lock()
    _handles: dict[int, object] = {}
    _REPO_MARK = os.sep + "omnigent" + os.sep
    _SELF = os.path.abspath(__file__)

    def _fh():
        pid = os.getpid()
        handle = _handles.get(pid)
        if handle is None:
            handle = open(  # noqa: SIM115
                os.path.join(_TAP_DIR, f"{_ROLE}-{pid}.jsonl"), "a", buffering=1
            )
            handle.write(json.dumps({"k": "hdr", "role": _ROLE, "argv": sys.argv[:4]}) + "\n")
            _handles[pid] = handle
        return handle

    def _emit(record: dict) -> None:
        try:
            line = json.dumps(record, default=str)
            with _lock:
                _fh().write(line + "\n")
        except Exception:  # noqa: BLE001 - never break the product path
            pass

    def _callers(depth: int = 3, skip: int = 2) -> list[str]:
        """First *depth* omnigent frames above the hook, as ``path:line:func``."""
        out: list[str] = []
        try:
            frame = sys._getframe(skip)
        except ValueError:
            return out
        while frame is not None and len(out) < depth:
            filename = frame.f_code.co_filename
            idx = filename.rfind(_REPO_MARK + "omnigent" + os.sep)
            if idx >= 0 and filename != _SELF:
                rel = filename[idx + 1 :]
                out.append(f"{rel}:{frame.f_lineno}:{frame.f_code.co_name}")
            frame = frame.f_back
        return out

    # ── asyncio.sleep ───────────────────────────────────────
    _orig_sleep = asyncio.sleep

    async def _tap_sleep(delay, result=None):
        if delay and delay > 0:
            caller = sys._getframe(1)
            where = [f"{caller.f_code.co_filename.rsplit(os.sep, 2)[-1]}:{caller.f_lineno}:{caller.f_code.co_name}"]
            if delay < 300:
                start = time.time_ns()
                try:
                    return await _orig_sleep(delay, result)
                finally:
                    _emit(
                        {
                            "k": "sleep",
                            "t": start,
                            "t1": time.time_ns(),
                            "d": delay,
                            "at": where[0],
                        }
                    )
        return await _orig_sleep(delay, result)

    asyncio.sleep = _tap_sleep
    asyncio.tasks.sleep = _tap_sleep

    # ── module patches ──────────────────────────────────────
    def _patch_fastapi(module) -> None:
        original = module.FastAPI.__call__

        async def __call__(self, scope, receive, send):
            if scope.get("type") != "http":
                return await original(self, scope, receive, send)
            start = time.time_ns()
            marks: dict[str, int] = {}
            status: list[int] = [0]

            async def _send(message):
                mtype = message.get("type")
                if mtype == "http.response.start":
                    marks["rs"] = time.time_ns()
                    status[0] = message.get("status", 0)
                elif mtype == "http.response.body" and "fb" not in marks:
                    marks["fb"] = time.time_ns()
                await send(message)

            try:
                return await original(self, scope, receive, _send)
            finally:
                _emit(
                    {
                        "k": "asgi",
                        "t": start,
                        "rs": marks.get("rs"),
                        "fb": marks.get("fb"),
                        "t1": time.time_ns(),
                        "m": scope.get("method"),
                        "p": scope.get("path"),
                        "q": (scope.get("query_string") or b"")[:80].decode("latin-1"),
                        "st": status[0],
                        "app": getattr(self, "title", ""),
                    }
                )

        module.FastAPI.__call__ = __call__

    def _patch_httpx(module) -> None:
        original = module.AsyncClient.send

        async def send(self, request, *args, **kwargs):
            start = time.time_ns()
            where = _callers(3, 2)
            err = None
            try:
                response = await original(self, request, *args, **kwargs)
                return response
            except BaseException as exc:
                err = type(exc).__name__
                raise
            finally:
                _emit(
                    {
                        "k": "http_out",
                        "t": start,
                        "t1": time.time_ns(),
                        "m": request.method,
                        "u": str(request.url)[:160],
                        "at": where,
                        "err": err,
                        "stream": bool(kwargs.get("stream")),
                    }
                )

        module.AsyncClient.send = send

    _TABLE = re.compile(r"\b(?:FROM|INTO|UPDATE)\s+[\"`]?(\w+)", re.IGNORECASE)

    def _patch_sqlalchemy(module) -> None:
        from sqlalchemy import event
        from sqlalchemy.engine import Engine

        local = threading.local()

        def before(conn, cursor, statement, parameters, context, executemany):
            local.start = time.time_ns()

        def after(conn, cursor, statement, parameters, context, executemany):
            start = getattr(local, "start", None) or time.time_ns()
            verb = statement.lstrip().split(None, 1)[0].upper() if statement else ""
            match = _TABLE.search(statement or "")
            _emit(
                {
                    "k": "sql",
                    "t": start,
                    "t1": time.time_ns(),
                    "v": verb,
                    "tb": match.group(1) if match else "",
                    "at": _callers(3, 2),
                    "th": threading.current_thread().name[:20],
                }
            )

        event.listen(Engine, "before_cursor_execute", before)
        event.listen(Engine, "after_cursor_execute", after)

    def _event_type(item) -> str:
        if isinstance(item, dict):
            return str(item.get("type", ""))
        return type(item).__name__

    def _patch_session_stream(module) -> None:
        original = module.publish

        def publish(conversation_id, event, *args, **kwargs):
            start = time.time_ns()
            try:
                return original(conversation_id, event, *args, **kwargs)
            finally:
                rec = {
                    "k": "fanout",
                    "t": start,
                    "t1": time.time_ns(),
                    "ty": _event_type(event),
                    "sid": conversation_id,
                }
                if rec["ty"] == "session.status" and isinstance(event, dict):
                    rec["status"] = event.get("status")
                _emit(rec)

        module.publish = publish

    def _patch_bounded_queue(module) -> None:
        original = module.bounded_put

        def bounded_put(queue, item, *args, **kwargs):
            if kwargs.get("what") == "event queue":
                rec = {"k": "rpub", "t": time.time_ns(), "ty": _event_type(item)}
                if rec["ty"] == "session.status" and isinstance(item, dict):
                    rec["status"] = item.get("status")
                _emit(rec)
            return original(queue, item, *args, **kwargs)

        module.bounded_put = bounded_put

    def _patch_frames(module) -> None:
        original_encode = module.encode_frame
        original_decode = module.decode_frame

        def encode_frame(frame):
            text = original_encode(frame)
            _emit(
                {
                    "k": "fenc",
                    "t": time.time_ns(),
                    "f": type(frame).__name__,
                    "n": len(text),
                    "path": getattr(frame, "path", None),
                }
            )
            return text

        def decode_frame(text):
            frame = original_decode(text)
            _emit(
                {
                    "k": "fdec",
                    "t": time.time_ns(),
                    "f": type(frame).__name__,
                    "n": len(text),
                    "path": getattr(frame, "path", None),
                }
            )
            return frame

        module.encode_frame = encode_frame
        module.decode_frame = decode_frame

    def _patch_openai_transform(module) -> None:
        original = module.async_maybe_transform

        async def async_maybe_transform(data, expected_type, *args, **kwargs):
            start = time.time_ns()
            try:
                return await original(data, expected_type, *args, **kwargs)
            finally:
                _emit(
                    {
                        "k": "sdk_transform",
                        "t": start,
                        "t1": time.time_ns(),
                        "type": getattr(expected_type, "__name__", str(expected_type))[:60],
                    }
                )

        module.async_maybe_transform = async_maybe_transform

    _TARGETS = {
        "openai._utils._transform": _patch_openai_transform,
        "fastapi.applications": _patch_fastapi,
        "httpx._client": _patch_httpx,
        "sqlalchemy": _patch_sqlalchemy,
        "omnigent.runtime.session_stream": _patch_session_stream,
        "omnigent.runner.bounded_queue": _patch_bounded_queue,
        "omnigent.runner.transports.ws_tunnel.frames": _patch_frames,
    }

    class _TapFinder(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path, target=None):
            patch = _TARGETS.get(name)
            if patch is None:
                return None
            for finder in sys.meta_path:
                if finder is self or not hasattr(finder, "find_spec"):
                    continue
                spec = finder.find_spec(name, path, target)
                if spec is not None:
                    break
            else:
                return None
            if spec.loader is None:
                return None
            original_exec = spec.loader.exec_module

            def exec_module(module, _orig=original_exec, _patch=patch):
                _orig(module)
                try:
                    _patch(module)
                except Exception as exc:  # noqa: BLE001
                    _emit({"k": "tap_error", "mod": module.__name__, "err": repr(exc)})

            spec.loader.exec_module = exec_module
            return spec

    sys.meta_path.insert(0, _TapFinder())

    # ── optional main-thread stack sampler (attribution runs only) ──
    _SAMPLE_MS = float(os.environ.get("HOPS_SAMPLE_MS", "0") or 0)
    if _SAMPLE_MS > 0 and _ROLE in os.environ.get("HOPS_SAMPLE_ROLES", "server,runner").split(","):
        _main_ident = threading.main_thread().ident
        sys.setswitchinterval(_SAMPLE_MS / 2000.0)

        def _frame_chain(frame, depth: int = 6) -> list[str]:
            out: list[str] = []
            leaf = None
            while frame is not None and len(out) < depth:
                filename = frame.f_code.co_filename
                if leaf is None:
                    leaf = f"{os.path.basename(filename)}:{frame.f_code.co_name}"
                idx = filename.rfind(_REPO_MARK + "omnigent" + os.sep)
                if idx >= 0:
                    out.append(f"{filename[idx + 10 :]}:{frame.f_lineno}:{frame.f_code.co_name}")
                frame = frame.f_back
            return [leaf or "?", *out]

        _IDLE_LEAVES = {
            "runners.py:run",
            "threading.py:wait",
            "selectors.py:select",
            "thread.py:_worker",
            "queue.py:get",
            "threading.py:_wait_for_tstate_lock",
            "sitecustomize.py:_sampler",
            "_runner.py:_watch",
        }

        def _sampler() -> None:
            interval = _SAMPLE_MS / 1000.0
            buf: list[str] = []
            while True:
                time.sleep(interval)
                now = time.time_ns()
                names = {th.ident: th.name for th in threading.enumerate()}
                me = threading.get_ident()
                for ident, frame in sys._current_frames().items():
                    if ident == me:
                        continue
                    chain = _frame_chain(frame)
                    if chain[0] in _IDLE_LEAVES:
                        continue
                    buf.append(
                        json.dumps(
                            {
                                "k": "sample",
                                "t": now,
                                "th": "main" if ident == _main_ident else names.get(ident, "?")[:24],
                                "s": chain,
                            }
                        )
                    )
                if len(buf) >= 200:
                    with _lock:
                        _fh().write("\n".join(buf) + "\n")
                    buf.clear()

        threading.Thread(target=_sampler, name="hops-sampler", daemon=True).start()
