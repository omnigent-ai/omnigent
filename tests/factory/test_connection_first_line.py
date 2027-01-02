"""A rule watcher's first line, the provider definition fields it reads, and its prompt."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, NamedTuple, cast

import pytest

from omnigent.factory.beta.acceptance import delivery_key
from omnigent.factory.beta.connection_rules import (
    SOURCE_ID_FIELDS,
    ConnectionAccountRef,
    ConnectionRule,
    parse_first_line,
    parse_status_line,
)
from omnigent.factory.beta.watcher_prompt import rule_watcher_configuration
from omnigent.factory.connection_ids import EVENT_IDS, WATCH_STATUSES
from omnigent.factory.connectors.types import CAPABILITIES, RuleProvider, SourceOccurrence
from omnigent.factory.managed_tasks import (
    PROVIDERS,
    RULE_PROVIDERS,
    first_line_source,
    first_line_text,
)
from omnigent.factory.session_messaging import rule_context

# The whole configuration existing GitHub rule watchers were saved with, never regenerated.
GITHUB_WATCHER = Path(__file__).parent / "fixtures/github_issue_opened_watcher.json"
SITE = "https://jira.example.test"


class Watched(NamedTuple):
    """A provider's rule on one source, and its watcher's forward of item 12."""

    event: str
    scope: dict[str, Any]
    #: The event's own id, where its forwards carry one.
    token: str | None
    #: The item's reference, its URL and its receipt's item and occurrence ids.
    item: str
    url: str
    ids: tuple[str, str]
    instance: str = "example"


WATCHED = {
    "github": Watched(
        "issue_opened",
        {"repository_id": 1296269, "repository": "example/widgets"},
        None,
        "example/widgets#12",
        "https://github.com/example/widgets/issues/12",
        ("12", "12"),
    ),
    "jira": Watched(
        "issue_created",
        {"project_id": "10000", "project": "EX", "site_url": SITE},
        "10042",
        "EX-12",
        f"{SITE}/browse/EX-12",
        ("10042", "10042"),
    ),
    # A service's name can hold spaces, so the line names the service by its id.
    "pagerduty": Watched(
        "incident_created",
        {"service_id": "PEXAMPLE", "service": "Example service"},
        "Q1EXAMPLE",
        "PEXAMPLE#12",
        "https://example.pagerduty.com/incidents/Q1EXAMPLE",
        ("Q1EXAMPLE", "Q1EXAMPLE"),
        "example.pagerduty.com",
    ),
}
# The same item named another way: a host, a source, an event the rule doesn't watch, an id
# its event doesn't carry or lacks, or a line that names no item.
REFUSED = {
    "github": {
        "other_host": "GitHub example/widgets#12 issue_opened https://example.test/example/widgets/issues/12",
        "other_source_url": "GitHub example/widgets#12 issue_opened https://github.com/example/tools/issues/12",
        "other_source": "GitHub example/tools#12 issue_opened https://github.com/example/widgets/issues/12",
        "other_event": "GitHub example/widgets#12 pr_opened https://github.com/example/widgets/issues/12",
        "event_id": "GitHub example/widgets#12 issue_opened 123 https://github.com/example/widgets/issues/12",
        "prose": "A new issue was opened",
    },
    "jira": {
        "other_host": "Jira EX-12 issue_created 10042 https://other.example.test/browse/EX-12",
        "other_source_url": f"Jira EX-12 issue_created 10042 {SITE}/browse/OT-12",
        "other_source": f"Jira OT-12 issue_created 10042 {SITE}/browse/EX-12",
        "other_event": f"Jira EX-12 assignee_changed 10042 {SITE}/browse/EX-12",
        "no_event_id": f"Jira EX-12 issue_created {SITE}/browse/EX-12",
        "key_as_event_id": f"Jira EX-12 issue_created EX-12 {SITE}/browse/EX-12",
        "prose": "A new issue was opened",
    },
    "pagerduty": {
        "other_incident_url": "PagerDuty PEXAMPLE#12 incident_created Q1EXAMPLE https://example.pagerduty.com/incidents/Q1OTHER",
    },
}


def _rule(provider: str) -> ConnectionRule:
    watched = WATCHED[provider]
    return ConnectionRule(
        id="1" * 32,
        project_id="2" * 32,
        provider=cast(RuleProvider, provider),
        provider_instance=watched.instance,
        source_scope=watched.scope,
        scope_key=f"{provider}:{watched.scope[SOURCE_ID_FIELDS[provider]]}",
        account_ref=ConnectionAccountRef("example", "owner@example.test"),
        events=[watched.event],
        filters={},
        desired_state="active",
        revision=1,
        created_by="owner@example.test",
        created_at=1,
        request_key="3" * 32,
    )


@pytest.mark.parametrize("provider", sorted(WATCHED))
def test_a_first_line_names_the_occurrence_whose_url_the_rule_builds(provider: str) -> None:
    watched = WATCHED[provider]
    definition, event, url = PROVIDERS[provider], watched.event, watched.url
    source = cast(str, first_line_source(definition, watched.scope))
    line = first_line_text(definition, source, "12", event, url, watched.token)
    token = "" if watched.token is None else f" {watched.token}"
    assert line == f"{definition.name} {watched.item} {event}{token} {url}"
    source_id = str(watched.scope[SOURCE_ID_FIELDS[provider]])
    expected = SourceOccurrence(
        cast(RuleProvider, provider),
        watched.instance,
        source_id,
        *watched.ids,
        event,
        None,
        "",
        url,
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


@pytest.mark.parametrize("provider", sorted(WATCHED))
def test_a_status_line_names_its_rules_source_and_one_known_code(provider: str) -> None:
    rule, name = _rule(provider), PROVIDERS[provider].name
    source = cast(str, first_line_source(PROVIDERS[provider], rule.source_scope))
    for code in WATCH_STATUSES:
        line = f"{name} {source} status {code}"
        assert (parse_status_line(rule, line), parse_first_line(rule, line)) == (code, None)
    # Another source, an unknown code, more text, no code, or an item's line.
    refused = [
        f"{name} {source}X status ok",
        f"{name} {source} status unknown",
        f"{name} {source} status ok now",
        f"{name} {source} status",
        first_line_text(PROVIDERS[provider], source, "12", rule.events[0], WATCHED[provider].url),
    ]
    assert [parse_status_line(rule, line) for line in refused] == [None] * len(refused)


def test_a_jira_rule_without_a_stored_site_url_accepts_no_line() -> None:
    rule = _rule("jira")
    scope = {name: value for name, value in rule.source_scope.items() if name != "site_url"}
    line = f"Jira EX-12 issue_created 10042 {SITE}/browse/EX-12"
    assert parse_first_line(rule, line) is not None
    assert parse_first_line(replace(rule, source_scope=scope), line) is None


def test_a_github_forward_keeps_the_receipt_key_it_always_had() -> None:
    """Receipts already stored for GitHub forwards keep their keys, so a repeat of one stays a
    duplicate; test_a_github_rule_watcher_keeps_its_saved_configuration pins their watcher."""
    rule = _rule("github")
    watched = WATCHED["github"]
    line = first_line_text(
        PROVIDERS["github"], "example/widgets", "12", "issue_opened", watched.url
    )
    occurrence = parse_first_line(rule, line)
    assert occurrence is not None
    assert delivery_key(rule, occurrence) == (
        "c607d6114b12c18f024a62cbe35027e621699180ffcf384796da150b03d31fc3"
    )


@pytest.mark.parametrize("source", RULE_PROVIDERS)
def test_a_rule_providers_definition_reads_the_shared_tables(source: str) -> None:
    provider = PROVIDERS[source]
    assert provider.source_name not in (None, SOURCE_ID_FIELDS[source])
    assert provider.account_lookup
    assert provider.poll_instructions.keys() <= EVENT_IDS[source].keys()
    assert EVENT_IDS[source].keys() <= CAPABILITIES[cast(Any, source)].keys()
    if provider.live:
        assert provider.poll_instructions and provider.first_line is not None


def test_a_github_rule_watcher_keeps_its_saved_configuration() -> None:
    """Health and forwards compare each saved watcher with this configuration, so any changed
    byte would send every existing GitHub rule watcher to Repair and refuse its forwards."""
    event, scope = WATCHED["github"].event, WATCHED["github"].scope
    rule = _rule("github")
    configuration = rule_watcher_configuration(
        PROVIDERS["github"], rule.project_id, rule.id, scope["repository"], [event], scope
    )
    assert configuration == json.loads(GITHUB_WATCHER.read_text(encoding="utf-8"))
