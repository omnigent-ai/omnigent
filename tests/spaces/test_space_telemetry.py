"""The Space audit-attribute allowlist: its keys, enums and the no-content rule."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from omnigent import debug_logging as dl
from omnigent.spaces import telemetry
from omnigent.spaces.telemetry import clean_attributes, html_size_bucket, note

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
        "space_rpc_method": "other",
        "space_error_code": "OTHER",
        "space_error_reason": "other",
    }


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
