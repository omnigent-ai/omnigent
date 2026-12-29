"""A saved Slack trigger header is read with bounded work, and written unchanged."""

from __future__ import annotations

import hashlib
import json
import uuid

import pytest

from omnigent.factory import slack_trigger
from omnigent.factory.beta.slack_manager import manager_configuration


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

    assert slack_trigger.factory_target(manager) == (project_id, binding_id)
    decoded.clear()
    # Past the bound the header is not a manager's, and it is never decoded.
    assert slack_trigger.factory_target(prompt) is None
    assert decoded == []


def test_a_slack_watcher_saves_the_same_configuration_through_the_shared_prompt_writer() -> None:
    """Health compares each saved Slack watcher with this configuration, so any changed byte
    would send every existing watcher to Repair."""
    configuration = manager_configuration("1" * 32, "2" * 32, "C0EXAMPLE")
    encoded = json.dumps(configuration, sort_keys=True).encode()
    digest = "94bdf6df0824e47f4b5f8db1bd75e7e7ab7cb0a936b005834c2b41053da609b5"
    assert hashlib.sha256(encoded).hexdigest() == digest
