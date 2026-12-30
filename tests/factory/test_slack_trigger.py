"""A saved Slack trigger header is read with bounded work, and written unchanged."""

from __future__ import annotations

import hashlib
import json
import uuid

import pytest

from omnigent.factory.beta.slack_manager import manager_configuration
from omnigent.factory.managed_tasks import (
    WatcherKind,
    WatcherTarget,
    watcher_header,
    watcher_target,
)


def test_an_oversized_trigger_header_is_not_decoded(monkeypatch: pytest.MonkeyPatch) -> None:
    project_id, binding_id = uuid.uuid4().hex, uuid.uuid4().hex
    manager = manager_configuration(project_id, binding_id, "C0EXAMPLE")["prompt"]
    header, body = manager.split("\n", 1)
    config = json.loads(header.removeprefix("<!-- omnigent-trigger v1 ").removesuffix(" -->"))
    oversized = {**config, "instructions": "x" * 100_000}
    prompt = f"<!-- omnigent-trigger v1 {json.dumps(oversized)} -->\n{body}"
    decoded: list[str] = []
    real_loads = json.loads

    def loads(text: str, *args, **kwargs):
        decoded.append(text)
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(json, "loads", loads)

    assert watcher_target(manager) == WatcherTarget(project_id, binding_id, "slack_binding")
    decoded.clear()
    # Past the bound the header is not a manager's, and it is never decoded.
    assert watcher_target(prompt) is None
    assert decoded == []


@pytest.mark.parametrize(
    ("source", "ids", "kind"),
    [
        ("slack", {"bindingId"}, "slack_binding"),
        ("github", {"ruleId"}, "connection_rule"),
        ("jira", {"ruleId"}, "connection_rule"),
        ("github", {"bindingId", "ruleId"}, None),
        ("slack", {"ruleId"}, None),
        ("github", {"bindingId"}, None),
        ("example", {"ruleId"}, None),
    ],
)
def test_a_header_names_a_connection_of_its_providers_kind(
    source: str, ids: set[str], kind: WatcherKind | None
) -> None:
    project_id, connection_id = uuid.uuid4().hex, uuid.uuid4().hex
    target = {"projectId": project_id, **dict.fromkeys(ids, connection_id)}
    found = watcher_target(watcher_header({"source": source, "factoryTarget": target}) + "Watch")
    expected = None if kind is None else WatcherTarget(project_id, connection_id, kind, source)
    assert (found, found and found.provider) == (expected, expected and expected.provider)


def test_a_slack_watcher_saves_the_same_configuration_through_the_shared_prompt_writer() -> None:
    """Health compares each saved Slack watcher with this configuration, so any changed byte
    would send every existing watcher to Repair."""
    configuration = manager_configuration("1" * 32, "2" * 32, "C0EXAMPLE")
    encoded = json.dumps(configuration, sort_keys=True).encode()
    digest = "94bdf6df0824e47f4b5f8db1bd75e7e7ab7cb0a936b005834c2b41053da609b5"
    assert hashlib.sha256(encoded).hexdigest() == digest
