"""A saved Slack trigger header is read with bounded work."""

from __future__ import annotations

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

    monkeypatch.setattr(slack_trigger.json, "loads", loads)

    assert slack_trigger.factory_target(manager) == (project_id, binding_id)
    decoded.clear()
    # Past the bound the header is not a manager's, and it is never decoded.
    assert slack_trigger.factory_target(prompt) is None
    assert decoded == []
