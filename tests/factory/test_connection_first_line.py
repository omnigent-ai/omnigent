"""A rule watcher's first line, the provider definition fields it reads, and its prompt."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from omnigent.factory.beta.connection_rules import (
    SOURCE_ID_FIELDS,
    ConnectionAccountRef,
    ConnectionRule,
    parse_first_line,
)
from omnigent.factory.beta.watcher_prompt import rule_watcher_configuration
from omnigent.factory.connectors.types import CAPABILITIES, RuleProvider, SourceOccurrence
from omnigent.factory.managed_tasks import PROVIDERS, RULE_PROVIDERS, first_line_text
from omnigent.factory.session_messaging import rule_context

# The whole configuration existing GitHub rule watchers were saved with, never regenerated.
GITHUB_WATCHER = Path(__file__).parent / "fixtures/github_issue_opened_watcher.json"
SITE = "https://jira.example.test"
# Each provider with a rule watcher: its event, stored scope, and item 12's reference and URL.
WATCHED = {
    "github": (
        "issue_opened",
        {"repository_id": 1296269, "repository": "example/widgets"},
        "example/widgets#12",
        "https://github.com/example/widgets/issues/12",
    ),
    "jira": (
        "issue_created",
        {"project_id": "10000", "project": "EX", "site_url": SITE},
        "EX-12",
        f"{SITE}/browse/EX-12",
    ),
}
# The same item named another way: a host, a source or an event the rule doesn't watch,
# or a line that names no item.
REFUSED = {
    "github": {
        "other_host": "GitHub example/widgets#12 issue_opened https://example.test/example/widgets/issues/12",
        "other_source_url": "GitHub example/widgets#12 issue_opened https://github.com/example/tools/issues/12",
        "other_source": "GitHub example/tools#12 issue_opened https://github.com/example/widgets/issues/12",
        "other_event": "GitHub example/widgets#12 pr_opened https://github.com/example/widgets/issues/12",
        "prose": "A new issue was opened",
    },
    "jira": {
        "other_host": "Jira EX-12 issue_created https://other.example.test/browse/EX-12",
        "other_source_url": f"Jira EX-12 issue_created {SITE}/browse/OT-12",
        "other_source": f"Jira OT-12 issue_created {SITE}/browse/EX-12",
        "other_event": f"Jira EX-12 assignee_changed {SITE}/browse/EX-12",
        "prose": "A new issue was opened",
    },
}


def _rule(provider: str) -> ConnectionRule:
    event, scope, _, _ = WATCHED[provider]
    return ConnectionRule(
        id="1" * 32,
        project_id="2" * 32,
        provider=cast(RuleProvider, provider),
        provider_instance="example",
        source_scope=scope,
        scope_key=f"{provider}:{scope[SOURCE_ID_FIELDS[provider]]}",
        account_ref=ConnectionAccountRef("example", "owner@example.test"),
        events=[event],
        filters={},
        desired_state="active",
        revision=1,
        created_by="owner@example.test",
        created_at=1,
        request_key="3" * 32,
    )


@pytest.mark.parametrize("provider", sorted(WATCHED))
def test_a_first_line_names_the_occurrence_whose_url_the_rule_builds(provider: str) -> None:
    event, scope, item, url = WATCHED[provider]
    definition = PROVIDERS[provider]
    source = scope[cast(str, definition.source_name)]
    line = first_line_text(definition, source, "12", event, url)
    assert line == f"{definition.name} {item} {event} {url}"
    # GitHub numbers are unique only within a repository; a Jira key names its project.
    item_id = "12" if provider == "github" else item
    source_id = str(scope[SOURCE_ID_FIELDS[provider]])
    expected = SourceOccurrence(
        cast(RuleProvider, provider), "example", source_id, item_id, item_id, event, None, "", url
    )
    rule = _rule(provider)
    assert parse_first_line(rule, line) == expected
    # The Lead reads the item's link from the server's own lines, built from the rule.
    context = rule_context(definition, rule.project_id, rule.id, url=expected.url)
    assert f"connection {rule.id}.\nItem: {url}\n" in context


@pytest.mark.parametrize(
    ("provider", "change"),
    [(provider, change) for provider in sorted(REFUSED) for change in REFUSED[provider]],
)
def test_a_first_line_naming_anything_but_the_rules_item_is_refused(
    provider: str, change: str
) -> None:
    assert parse_first_line(_rule(provider), REFUSED[provider][change]) is None


def test_a_jira_rule_without_a_stored_site_url_accepts_no_line() -> None:
    rule = _rule("jira")
    scope = {name: value for name, value in rule.source_scope.items() if name != "site_url"}
    line = f"Jira EX-12 issue_created {SITE}/browse/EX-12"
    assert parse_first_line(replace(rule, source_scope=scope), line) is None


@pytest.mark.parametrize("source", RULE_PROVIDERS)
def test_a_rule_providers_definition_reads_the_shared_tables(source: str) -> None:
    provider = PROVIDERS[source]
    assert provider.source_name not in (None, SOURCE_ID_FIELDS[source])
    assert provider.poll_instructions.keys() <= CAPABILITIES[cast(Any, source)].keys()
    if provider.live:
        assert provider.poll_instructions and provider.first_line is not None


def test_a_github_rule_watcher_keeps_its_saved_configuration() -> None:
    """Health and forwards compare each saved watcher with this configuration, so any changed
    byte would send every existing GitHub rule watcher to Repair and refuse its forwards."""
    event, scope, _, _ = WATCHED["github"]
    rule = _rule("github")
    configuration = rule_watcher_configuration(
        PROVIDERS["github"], rule.project_id, rule.id, scope["repository"], [event], scope
    )
    assert configuration == json.loads(GITHUB_WATCHER.read_text(encoding="utf-8"))
