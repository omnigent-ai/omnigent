"""GitHub issue polling accepts only supported, intact web trigger settings."""

import json

import pytest

from omnigent.server.scheduled.github_trigger_config import (
    GitHubIssueTriggerWorker,
    parse_github_issue_trigger,
)

_BODY = (
    "This automation watches GitHub and starts one Omnigent session for each new issue.\n"
    "Handle the issue 🐛."
)
_CONFIG = {
    "source": "github",
    "event": "issue",
    "scope": "sample/one, sample/two",
    "scopeOperator": "in",
    "conditions": [
        {"field": "label", "operator": "is", "value": "needs triage"},
        {"field": "author", "operator": "is_not", "value": "@sample-bot"},
        {"field": "assignee", "operator": "empty", "value": ""},
    ],
    "instructions": "Inspect <issue> 🐛",
    "linkBack": False,
    "worker": {"placement": "same_host", "agentId": None, "model": "", "effort": ""},
}
# Generated with triggerFingerprint in web/src/components/scheduled/triggerTemplates.ts.
_FINGERPRINT = "0d145cec8e773e"


def _prompt(config=_CONFIG, *, body=_BODY, fingerprint=_FINGERPRINT):
    header = json.dumps({**config, "fingerprint": fingerprint}, ensure_ascii=False)
    header = header.replace("<", "\\u003c").replace(">", "\\u003e")
    return f"<!-- omnigent-trigger v1 {header} -->\n{body}"


def test_reads_web_settings_and_compiles_issue_query():
    config = parse_github_issue_trigger(_prompt())

    assert config is not None
    assert config.repositories == ("sample/one", "sample/two")
    assert (
        config.query == 'repo:sample/one repo:sample/two is:issue label:"needs triage"'
        " -author:sample-bot no:assignee"
    )
    assert config.instructions == "Inspect <issue> 🐛"
    assert config.link_back is False
    assert config.worker == GitHubIssueTriggerWorker("same_host", None, None, None, None)
    assert config.task_session_mode == "new"


def test_reads_shared_worker_settings():
    saved = dict(
        _CONFIG,
        taskSessionMode="continue",
        worker={
            "placement": "managed",
            "agentId": "agent_example",
            "model": "",
            "effort": "high",
            "permissionMode": "plan",
        },
    )
    config = parse_github_issue_trigger(_prompt(saved, fingerprint="0bea1813bfcc73"))

    assert config is not None
    assert config.worker == GitHubIssueTriggerWorker(
        "managed", "agent_example", None, "high", "plan"
    )
    assert config.task_session_mode == "continue"


@pytest.mark.parametrize(
    "prompt",
    [
        _BODY,
        _prompt().replace("v1", "v2", 1),
        _prompt(body=f"{_BODY}\nA manual edit"),
        _prompt(dict(_CONFIG, instructions="A manual edit")),
        _prompt(dict(_CONFIG, event="pr")),
        _prompt(dict(_CONFIG, scope=None)),
    ],
)
def test_preserves_legacy_and_edited_prompts(prompt):
    assert parse_github_issue_trigger(prompt) is None


@pytest.mark.parametrize(
    ("condition", "fingerprint"),
    [
        ({"field": "assignee", "operator": "is", "value": "me"}, "1ae4a821584459"),
        ({"field": "qualifiers", "operator": "is", "value": "org:sample"}, "182fa115e2a193"),
        ({"field": "label", "operator": "empty", "value": ""}, "0e7a12c9f1b526"),
    ],
)
def test_preserves_prompts_with_unsupported_filters(condition, fingerprint):
    assert (
        parse_github_issue_trigger(
            _prompt(dict(_CONFIG, conditions=[condition]), fingerprint=fingerprint)
        )
        is None
    )
