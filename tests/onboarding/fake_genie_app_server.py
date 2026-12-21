"""A stand-in ``genie`` executable for tests, scripted per test.

``genie --version`` prints the scenario's ``version``. Bare ``genie`` is Genie's own
onboarding: it signs in to ``onboard`` (``{"profile", "host"}``) by writing Genie's
config, or exits 1 without one. ``genie app-server`` speaks stdio JSON-RPC lines.

The scenario file named by ``FAKE_GENIE_SCENARIO`` holds:

- ``exit_before_initialize``: print this to stderr and exit 1 before answering.
- ``call_error``: answer every Genie method with this JSON-RPC error.
- ``profiles``: what ``account/databricks/discover`` lists, with ``login_command``
  as its ``loginCommand``. A completed sign-in with a ``host`` adds a profile.
- ``replies``: ``{method: {"result": ...} | {"error": ...}}``. Unscripted, ``setup``
  takes a listed profile and the startup check is available, as for a working Genie.
- ``no_reply``: methods to read and never answer.
- ``login``: ``{"success": bool, "error": ..., "hold": bool, "browser_disabled": bool,
  "finish_on_cancel": bool}`` for ``account/databricks/login/start``, whose completion
  follows as ``account/login/completed``. ``"hold": true`` waits for
  ``account/login/cancel``, ``"finish_on_cancel": true`` then completes successfully
  (the sign-in won the race), and ``"browser_disabled": true`` refuses the sign-in as
  Genie does under BROWSER=none. Like Genie, ``login/start`` needs a ``profile`` and
  answers only a ``loginId``.

A list in place of ``exit_before_initialize`` or a reply is used up one item per start
or request, keeping its last item. Like Genie, an ``account/databricks/setup`` answered
``selected`` writes ``$GENIE_HOME/config.toml`` for that profile. Changes are written
back to the scenario file, so the next ``genie`` process sees them.

Every request it reads is appended to the JSON-lines file ``FAKE_GENIE_LOG``.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

_LOGIN_ID = "login-1"
_BROWSER_DISABLED = {
    "code": -32600,
    "message": (
        "Browser sign-in is disabled because `BROWSER=none`. "
        "Run the command below in another terminal."
    ),
}


def genie_config_text(profile: str, host: str) -> str:
    """Return the ``config.toml`` Genie writes once it uses *profile* on *host*."""
    return (
        'model_provider = "databricks"\n\n'
        "[model_providers.databricks]\n"
        f"base_url = {json.dumps(host + '/serving-endpoints')}\n\n"
        "[model_providers.databricks.auth]\n"
        f'args = ["auth", "token", "--profile", {json.dumps(profile)}]\n'
    )


def main(argv: list[str]) -> int:
    """Act as ``genie`` run with *argv*."""
    scenario_path = Path(os.environ["FAKE_GENIE_SCENARIO"])
    scenario = json.loads(scenario_path.read_text())
    if argv == ["--version"]:
        print(scenario.get("version", "genie 0.6.0"))
        return 0
    if not argv:
        return _onboard(scenario)
    if argv != ["app-server"]:
        print(f"genie: unexpected arguments {argv}", file=sys.stderr)
        return 2
    return _serve(scenario, scenario_path)


def _onboard(scenario: dict[str, Any]) -> int:
    onboard = scenario.get("onboard")
    if not onboard:
        return 1
    _write_genie_config(onboard["profile"], onboard["host"])
    return 0


def _serve(scenario: dict[str, Any], scenario_path: Path) -> int:
    def take(container: dict[str, Any], key: str, default: object = None) -> object:
        value = container.get(key, default)
        if isinstance(value, list) and value:
            if len(value) > 1:
                container[key] = value[1:]
                scenario_path.write_text(json.dumps(scenario))
            return value[0]
        return value

    if text := take(scenario, "exit_before_initialize"):
        print(text, file=sys.stderr, flush=True)
        return 1
    log_path = os.environ["FAKE_GENIE_LOG"]
    login = scenario.get("login", {})
    replies = scenario.setdefault("replies", {})
    started: dict[str, Any] = {}
    for line in sys.stdin:
        message = json.loads(line)
        with open(log_path, "a") as log:
            log.write(json.dumps(message) + "\n")
        request_id = message.get("id")
        if request_id is None:
            continue  # a notification, e.g. "initialized"
        method = message.get("method")
        params = message.get("params") or {}
        if method == "initialize":
            _send({"id": request_id, "result": {"userAgent": "genie/0.0.0"}})
        elif method in scenario.get("no_reply", []):
            continue
        elif error := scenario.get("call_error"):
            _send({"id": request_id, "error": error})
        elif method == "account/databricks/login/start":
            if not isinstance(params.get("profile"), str):
                _send({"id": request_id, "error": {"code": -32602, "message": "missing profile"}})
                continue
            if login.get("browser_disabled"):
                _send({"id": request_id, "error": _BROWSER_DISABLED})
                continue
            _send({"id": request_id, "result": {"loginId": _LOGIN_ID}})
            started = params
            if login.get("hold"):
                continue
            success = login.get("success", True)
            if success:
                _add_profile(scenario, scenario_path, params)
            _completed(success, login.get("error"))
        elif method == "account/login/cancel":
            _send({"id": request_id, "result": {}})
            if login.get("finish_on_cancel"):
                _add_profile(scenario, scenario_path, started)
                _completed(True, None)
            else:
                _completed(False, "Login was not completed")
        elif method == "account/databricks/discover" and method not in replies:
            profiles = scenario.get("profiles", [])
            result = {"profiles": profiles, "loginCommand": scenario.get("login_command")}
            _send({"id": request_id, "result": result})
        else:
            reply = take(replies, method, _default_reply(scenario, method, params))
            assert isinstance(reply, dict)
            _send({"id": request_id, **reply})
            if method == "account/databricks/setup" and "result" in reply:
                _record_selection(scenario, params, reply["result"])
    return 0


def _default_reply(scenario: dict[str, Any], method: str, params: dict[str, Any]) -> object:
    """Answer as a working Genie does: it takes a listed profile, and its check passes."""
    if method == "account/databricks/setup":
        listed = any(
            item["name"] == params.get("profile") for item in scenario.get("profiles", [])
        )
        if listed:
            return {"result": {"outcome": "selected"}}
        return {"result": {"outcome": "rejected", "message": "Unknown profile."}}
    if method == "account/databricks/runStartupCheck":
        return {"result": {"status": "available", "providerConfigured": True}}
    return {"result": {}}


def _add_profile(scenario: dict[str, Any], scenario_path: Path, params: dict[str, Any]) -> None:
    """Keep the profile a sign-in with a host created, as the Databricks CLI would."""
    if isinstance(params.get("host"), str):
        scenario.setdefault("profiles", []).append(
            {"name": params["profile"], "host": params["host"]}
        )
        scenario_path.write_text(json.dumps(scenario))


def _record_selection(
    scenario: dict[str, Any], params: dict[str, Any], result: dict[str, Any]
) -> None:
    """Write Genie's config for a profile it was asked to use and took."""
    if result.get("outcome") != "selected":
        return
    host = next(
        (
            item["host"]
            for item in scenario.get("profiles", [])
            if item["name"] == params["profile"]
        ),
        "https://unlisted.example.com",
    )
    _write_genie_config(params["profile"], host)


def _write_genie_config(profile: str, host: str) -> None:
    if not os.environ.get("GENIE_HOME"):
        raise SystemExit("fake genie: set GENIE_HOME so a test never writes ~/.genie")
    home = Path(os.environ["GENIE_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(genie_config_text(profile, host))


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
    sys.exit(main(sys.argv[1:]))
