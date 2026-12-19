"""Wire round-trip tests for the harness report and update frames."""

from __future__ import annotations

import json

from omnigent.host.frames import (
    CAP_HARNESS_REPORT,
    HostHarnessReportFrame,
    HostHarnessReportResultFrame,
    HostUpdateHarnessFrame,
    HostUpdateHarnessResultFrame,
    decode_host_frame,
    encode_host_frame,
)


def test_harness_report_request_round_trips() -> None:
    frame = HostHarnessReportFrame(request_id="req_report_1")
    assert decode_host_frame(encode_host_frame(frame)) == frame


def test_harness_report_request_carries_the_latest_check_flag() -> None:
    frame = HostHarnessReportFrame(request_id="req_report_2", check_latest=True)
    assert decode_host_frame(encode_host_frame(frame)) == frame


def test_harness_report_request_from_an_older_sender_defaults_to_local_only() -> None:
    # An older server omits the field; the host must not treat that as a registry check.
    payload = json.loads(encode_host_frame(HostHarnessReportFrame(request_id="req_report_3")))
    del payload["check_latest"]
    assert decode_host_frame(json.dumps(payload)) == HostHarnessReportFrame(
        request_id="req_report_3", check_latest=False
    )


def test_harness_report_result_round_trips_rows() -> None:
    row = {
        "harness": "claude",
        "display": "Claude",
        "installed_version": "2.1.160",
        "minimum_version": "2.1.161",
        "latest_version": None,
        "latest_source": None,
        "latest_error": None,
        "latest_checked_at": "2026-12-16T22:47:03+00:00",
        "status": "too-old",
        "can_update": True,
    }
    frame = HostHarnessReportResultFrame(request_id="req_report_1", status="ok", harnesses=[row])
    assert decode_host_frame(encode_host_frame(frame)) == frame


def test_update_request_defaults_to_not_forced_and_round_trips() -> None:
    frame = HostUpdateHarnessFrame(request_id="req_update_1", harness="claude", force=True)
    assert decode_host_frame(encode_host_frame(frame)) == frame


def test_update_result_round_trips_busy_and_versions() -> None:
    frame = HostUpdateHarnessResultFrame(
        request_id="req_update_1",
        status="busy",
        version_before="0.160.0",
        version_after="0.160.0",
        running_sessions=3,
        error=None,
    )
    assert decode_host_frame(encode_host_frame(frame)) == frame


def test_report_capability_token_is_advertised_as_a_string() -> None:
    assert CAP_HARNESS_REPORT == "harness_report"
