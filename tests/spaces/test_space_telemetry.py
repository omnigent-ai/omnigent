"""The Space audit-attribute allowlist: its keys, enums and the no-content rule."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from omnigent import debug_logging as dl
from omnigent.spaces import telemetry
from omnigent.spaces.telemetry import (
    BUILTIN_SPACE_TEMPLATES,
    clean_attributes,
    html_size_bucket,
    note,
    record_space_created,
    record_space_link,
)

_SECRET = "Quarterly board <b>SECRET</b> https://example.test/x?token=SECRET"


@pytest.fixture()
def request_bag() -> Iterator[None]:
    """A fresh audit bag, as the server middleware sets up for each request.

    Restores the context's prior bag on teardown, so no later test sees this one.
    """
    token = dl._audit_attrs_var.set({})
    yield
    dl._audit_attrs_var.reset(token)


def test_note_records_enum_boolean_count_and_identifier_fields(request_bag: None) -> None:
    note(
        space_caller="agent",
        space_publish_kind="republish",
        space_action_state="running",
        space_draft=True,
        space_merged=False,
        space_capability_count=2,
        space_id="space-abc_1",
        space_action_id="act-1",
    )

    assert dl.current_request_audit_attrs() == {
        "space_caller": "agent",
        "space_publish_kind": "republish",
        "space_action_state": "running",
        "space_draft": "true",
        "space_merged": "false",
        "space_capability_count": "2",
        "space_id": "space-abc_1",
        "space_action_id": "act-1",
    }


def test_note_drops_values_that_do_not_fit_their_field(request_bag: None) -> None:
    note(
        space_publish_kind="Quarterly board",  # not in the enum: dropped
        space_draft="yes",  # not a boolean
        space_capability_count=-1,  # not a non-negative count
        space_action_id="Not An ID With Spaces",  # does not match the ID form
        space_action_state=["running"],  # not a string
        space_comment_status=None,  # absent values are dropped
    )

    assert dl.current_request_audit_attrs() == {}


def test_out_of_set_rpc_method_and_error_code_map_to_other(request_bag: None) -> None:
    note(
        space_rpc_method="data.v1.drop_everything",
        space_error_code="SOME_NEW_CODE",
        space_error_reason="free text from a message",
    )

    assert dl.current_request_audit_attrs() == {
        "space_rpc_method": "other",
        "space_error_code": "OTHER",
        "space_error_reason": "other",
    }


def test_note_rejects_a_field_the_allowlist_does_not_define() -> None:
    with pytest.raises(ValueError, match="not a Space telemetry field"):
        note(space_title="Board")


def test_free_text_reaches_no_field() -> None:
    # Passed to every field, free text survives only as the fallback words of the enums
    # that have one: never as the text itself.
    recorded = clean_attributes(dict.fromkeys(telemetry._KNOWN, _SECRET))

    assert recorded == {
        "space_builtin_template": "other",
        "space_rpc_method": "other",
        "space_error_code": "OTHER",
        "space_error_reason": "other",
    }


@pytest.fixture()
def space_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[str], dict[tuple[tuple[str, str], ...], int]]]:
    """Collect real OTel SDK counters without a global provider or exporter."""
    from opentelemetry import metrics
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "1")
    monkeypatch.setattr(metrics, "get_meter", provider.get_meter)

    def counts(metric_name: str) -> dict[tuple[tuple[str, str], ...], int]:
        data = reader.get_metrics_data()
        if data is None:
            return {}
        totals: Counter[tuple[tuple[str, str], ...]] = Counter()
        for resource in data.resource_metrics:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    if metric.name != metric_name:
                        continue
                    for point in metric.data.data_points:
                        key = tuple(sorted((str(k), str(v)) for k, v in point.attributes.items()))
                        totals[key] += int(point.value)
        return dict(totals)

    try:
        yield counts
    finally:
        provider.shutdown()


def test_creation_source_and_link_audit_fields_are_allowlisted(request_bag: None) -> None:
    note(
        space_create_source="new_dialog_builtin_template",
        space_builtin_template="where-was-i",
        space_as_template=False,
        space_link_target="factory_project",
        space_link_action="replace",
        space_link_changed=True,
    )

    assert dl.current_request_audit_attrs() == {
        "space_create_source": "new_dialog_builtin_template",
        "space_builtin_template": "where-was-i",
        "space_as_template": "false",
        "space_link_target": "factory_project",
        "space_link_action": "replace",
        "space_link_changed": "true",
    }


def test_space_created_and_link_counters_record_only_bounded_labels(
    space_metrics: Callable[[str], dict[tuple[tuple[str, str], ...], int]],
) -> None:
    record_space_created(source="new_dialog_custom", caller="viewer", as_template=False)
    record_space_created(
        source="new_dialog_builtin_template",
        caller="viewer",
        builtin_template="where-was-i",
    )
    record_space_created(
        source="new_dialog_builtin_template",
        caller="viewer",
        builtin_template="unlisted-secret-name",
    )
    record_space_created(source="factory_lead", caller="agent", as_template=False)
    # Invalid source or caller is dropped without raising or recording free text.
    record_space_created(source="spoofed_source", caller="viewer")
    record_space_created(source="new_dialog_custom", caller="spoofed_caller")

    assert space_metrics("omnigent.spaces.created") == {
        (("as_template", "false"), ("caller", "viewer"), ("source", "new_dialog_custom")): 1,
        (
            ("as_template", "false"),
            ("builtin_template", "where-was-i"),
            ("caller", "viewer"),
            ("source", "new_dialog_builtin_template"),
        ): 1,
        (
            ("as_template", "false"),
            ("builtin_template", "other"),
            ("caller", "viewer"),
            ("source", "new_dialog_builtin_template"),
        ): 1,
        (("as_template", "false"), ("caller", "agent"), ("source", "factory_lead")): 1,
    }

    record_space_link(target="session", action="link", caller="viewer")
    record_space_link(target="session", action="unlink", caller="viewer")
    record_space_link(target="factory_project", action="replace", caller="agent")
    # Invalid labels are dropped safely.
    record_space_link(target="other", action="link", caller="viewer")
    record_space_link(target="session", action="delete", caller="viewer")

    assert space_metrics("omnigent.spaces.link.changes") == {
        (("action", "link"), ("caller", "viewer"), ("target", "session")): 1,
        (("action", "unlink"), ("caller", "viewer"), ("target", "session")): 1,
        (("action", "replace"), ("caller", "agent"), ("target", "factory_project")): 1,
    }


def test_builtin_space_templates_match_web_gallery() -> None:
    templates_ts = (
        Path(__file__).resolve().parents[2] / "web/src/spaces/templates/spaceTemplates.ts"
    )
    if not templates_ts.exists():
        pytest.skip("web template gallery source not present")
    source = templates_ts.read_text(encoding="utf-8")
    ids = set(re.findall(r'^\s*id:\s*"([a-z0-9-]+)",$', source, flags=re.MULTILINE))
    assert ids == set(BUILTIN_SPACE_TEMPLATES)


@pytest.mark.parametrize(
    ("size", "bucket"),
    [
        (0, "under_16_kb"),
        (16 * 1024 - 1, "under_16_kb"),
        (16 * 1024, "under_256_kb"),
        (256 * 1024, "under_1_mb"),
        (1024 * 1024 - 1, "under_1_mb"),
        (1024 * 1024, "over_1_mb"),
    ],
)
def test_html_size_is_bucketed(size: int, bucket: str) -> None:
    assert html_size_bucket(size) == bucket
