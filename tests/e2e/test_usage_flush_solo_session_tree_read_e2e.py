"""A solo session's cost report must not list its spawn tree.

A native harness reports a session's running cost several times a minute, and
the server re-publishes the session's subtree total after each report. A
top-level session with no sub-agents is its own whole tree, so that total is its
own stored usage: listing the tree for it is pure overhead on the most common
kind of session. A session that has a sub-agent still needs the listing, or its
badge would drop the sub-agent's spend.

Everything runs through a real server process. Sessions are created over the
HTTP API, cost reports are posted as the forwarder posts them, and the server's
own OpenTelemetry export reports the database work of each report.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session
from tests._helpers.otlp import OtlpTraceCollector
from tests._helpers.session import create_sub_agent_sessions

EVENTS_ROUTE_SPAN = "POST /v1/sessions/{session_id}/events"
_STATEMENT_KEYS = ("db.statement", "db.query.text")


def _statement(span: dict[str, Any]) -> str:
    attributes = span["attributes"]
    statement = next((attributes[key] for key in _STATEMENT_KEYS if key in attributes), "")
    return " ".join(statement.split())


def _report_cost(
    client: httpx.Client, collector: OtlpTraceCollector, session_id: str, cost: float
) -> list[dict[str, Any]]:
    """Post one cost report on ``session_id`` as the forwarder does; return its database spans."""
    response, spans = collector.traced_request(
        client,
        "POST",
        f"/v1/sessions/{session_id}/events",
        route_span=EVENTS_ROUTE_SPAN,
        json={
            "type": "external_session_usage",
            "data": {"cumulative_cost_usd": cost, "policy_cost_usd": cost, "model": "m1"},
        },
    )
    assert response.status_code == 202, response.text
    return [span for span in spans if "db.system" in span["attributes"]]


def _tree_listings(spans: list[dict[str, Any]]) -> list[str]:
    """The statements that list a spawn tree by its root id."""
    return [
        statement
        for statement in map(_statement, spans)
        if "root_conversation_id" in statement.partition(" WHERE ")[2]
    ]


def test_a_solo_sessions_cost_report_lists_no_spawn_tree(tmp_path: Path) -> None:
    with (
        OtlpTraceCollector() as collector,
        # The solo-session roll-up follows serving_capacity.
        isolated_local_server(
            tmp_path / "server",
            env={**collector.exporter_env(), "OMNIGENT_FEATURES": "serving_capacity"},
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=60) as client,
    ):
        solo = create_native_session(
            client, base_url, harness="claude", metadata={"title": "solo session"}
        )["session_id"]
        parent = create_native_session(
            client, base_url, harness="claude", metadata={"title": "parent session"}
        )
        create_sub_agent_sessions(
            client, agent_id=parent["agent_id"], parent_id=parent["session_id"], count=1
        )
        # Each session reports once, so each report rolls up inline.
        solo_spans = _report_cost(client, collector, solo, 0.25)
        parent_spans = _report_cost(client, collector, parent["session_id"], 0.25)

    assert solo_spans and any(map(_statement, solo_spans)), (
        "the server exported no database statements for the report; is tracing installed? "
        f"attributes seen: {sorted({key for span in solo_spans for key in span['attributes']})}"
    )
    assert _tree_listings(parent_spans), (
        "a session with a sub-agent listed no spawn tree, so this trace can't show tree reads"
    )
    assert _tree_listings(solo_spans) == [], (
        "a cost report on a session with no sub-agents listed its spawn tree "
        f"({len(_tree_listings(solo_spans))} of {len(solo_spans)} statements), "
        "though the session is its whole tree"
    )
