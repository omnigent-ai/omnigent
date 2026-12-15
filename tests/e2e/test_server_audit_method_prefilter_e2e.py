"""Real HTTP requests retain audit attribution without matching impossible methods."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session

_REPO = Path(__file__).resolve().parents[2]
_BOOTSTRAP = """
import contextvars
import json
import os
import time
from pathlib import Path

from fastapi.routing import APIRoute
from starlette.routing import Route

import omnigent.server.app as server

active = contextvars.ContextVar("audit_route_match_counts", default=None)
matches = Route.matches
resolve = server._resolve_audit_route
evidence = Path(os.environ["E2E_AUDIT_MATCHES_FILE"])


def counted_matches(self, scope):
    counts = active.get()
    if counts is not None:
        counts["total"] += 1
        if (
            type(self) in (Route, APIRoute)
            and self.methods and scope["method"] not in self.methods
        ):
            counts["incompatible"] += 1
    return matches(self, scope)


def observed_resolve(request):
    counts = {"total": 0, "incompatible": 0}
    token = active.set(counts)
    started = time.process_time()
    try:
        result = resolve(request)
    finally:
        cpu_s = time.process_time() - started
        active.reset(token)
    with evidence.open("a") as output:
        output.write(json.dumps({
            "method": request.method, "path": request.url.path,
            "attribution": result, "matches": counts, "cpu_s": cpu_s,
            "module_file": server.__file__,
        }) + "\\n")
    return result


Route.matches = counted_matches
server._resolve_audit_route = observed_resolve

from omnigent.cli import main

main()
"""


def test_session_http_requests_skip_method_incompatible_audit_matches(tmp_path: Path) -> None:
    evidence = tmp_path / "audit-matches.jsonl"
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_BOOTSTRAP,
            cwd=_REPO,
            env={
                "E2E_AUDIT_MATCHES_FILE": str(evidence),
                "OMNIGENT_SKIP_WEB_UI": "true",
            },
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=60) as client,
    ):
        session = create_native_session(client, base_url, harness="claude")
        session_id = session["session_id"]
        path = f"/v1/sessions/{session_id}"
        opened = client.get(
            path,
            params={"include_items": "false", "include_liveness": "false"},
        )
        assert opened.status_code == 200, opened.text
        updated = client.patch(path, json={"title": "Audit method check"})
        assert updated.status_code == 200, updated.text
        assert updated.json()["title"] == "Audit method check"
        deleted = client.delete(path)
        assert deleted.status_code == 200, deleted.text
        missing = client.get(path)
        assert missing.status_code == 404, missing.text
        wrong_method = client.put(path)
        assert wrong_method.status_code == 405, wrong_method.text

    records = [json.loads(line) for line in evidence.read_text().splitlines()]
    selected = [record for record in records if record["path"] in ("/v1/sessions", path)]
    print(json.dumps(selected))
    assert len(selected) == 6, selected
    expected = [
        ("POST", "create_session", "/v1/sessions", None),
        ("GET", "get_session", "/v1/sessions/{session_id}", session_id),
        ("PATCH", "update_session", "/v1/sessions/{session_id}", session_id),
        ("DELETE", "delete_session", "/v1/sessions/{session_id}", session_id),
        ("GET", "get_session", "/v1/sessions/{session_id}", session_id),
        ("PUT", "unmatched", "<unmatched>", None),
    ]
    assert [(record["method"], *record["attribution"]) for record in selected] == expected
    assert all(
        Path(record["module_file"]).resolve() == _REPO / "omnigent/server/app.py"
        for record in selected
    )
    assert all(record["matches"]["total"] > 0 for record in selected)
    assert all(record["matches"]["incompatible"] == 0 for record in selected)
