"""A stand-in ``genie app-server`` for tests: stdio JSON-RPC lines, scripted per test.

The scenario file named by ``FAKE_GENIE_SCENARIO`` holds:

- ``exit_before_initialize``: print this to stderr and exit 1 before answering.
- ``call_error``: answer every Genie method with this JSON-RPC error.
- ``replies``: ``{method: {"result": ...} | {"error": ...}}``.
- ``login``: ``{"success": bool, "error": ..., "hold": bool, "browser_disabled": bool}``
  for ``account/databricks/login/start``, whose completion follows as
  ``account/login/completed``; ``"hold": true`` waits for ``account/login/cancel``, and
  ``"browser_disabled": true`` refuses the sign-in as Genie does under BROWSER=none.
  Like Genie, ``login/start`` needs a ``profile`` and answers only a ``loginId``.

Every request it reads is appended to the JSON-lines file ``FAKE_GENIE_LOG``.
"""

from __future__ import annotations

import json
import os
import sys

_LOGIN_ID = "login-1"
_BROWSER_DISABLED = {
    "code": -32600,
    "message": (
        "Browser sign-in is disabled because `BROWSER=none`. "
        "Run the command below in another terminal."
    ),
}


def main() -> int:
    """Serve requests from stdin until it closes."""
    with open(os.environ["FAKE_GENIE_SCENARIO"]) as handle:
        scenario = json.load(handle)
    log_path = os.environ["FAKE_GENIE_LOG"]
    if text := scenario.get("exit_before_initialize"):
        print(text, file=sys.stderr, flush=True)
        return 1
    login = scenario.get("login", {})
    for line in sys.stdin:
        message = json.loads(line)
        with open(log_path, "a") as log:
            log.write(json.dumps(message) + "\n")
        request_id = message.get("id")
        if request_id is None:
            continue  # a notification, e.g. "initialized"
        method = message.get("method")
        if method == "initialize":
            _send({"id": request_id, "result": {"userAgent": "genie/0.0.0"}})
        elif error := scenario.get("call_error"):
            _send({"id": request_id, "error": error})
        elif method == "account/databricks/login/start":
            params = message.get("params") or {}
            if not isinstance(params.get("profile"), str):
                _send({"id": request_id, "error": {"code": -32602, "message": "missing profile"}})
            elif login.get("browser_disabled"):
                _send({"id": request_id, "error": _BROWSER_DISABLED})
            else:
                _send({"id": request_id, "result": {"loginId": _LOGIN_ID}})
            if login.get("hold") or login.get("browser_disabled"):
                continue
            if isinstance(params.get("profile"), str):
                _completed(login.get("success", True), login.get("error"))
        elif method == "account/login/cancel":
            _send({"id": request_id, "result": {}})
            _completed(False, "Login was not completed")
        else:
            reply = scenario.get("replies", {}).get(method, {"result": {}})
            _send({"id": request_id, **reply})
    return 0


def _completed(success: bool, error: str | None) -> None:
    _send(
        {
            "method": "account/login/completed",
            "params": {"loginId": _LOGIN_ID, "success": success, "error": error},
        }
    )


def _send(message: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    sys.exit(main())
