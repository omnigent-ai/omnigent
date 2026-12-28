"""A sandbox profile that declares its shipped harnesses gates the rest.

The provider's one profile ships only the Claude and Codex CLIs. Discovery and
session creation run against the real isolated server and installed provider;
provisioning is disconnected inside the provider, so nothing is launched.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from tests._helpers.live_server import isolated_local_server

PROFILE_ID = "claude-codex-image"
PROFILE_NAME = "Claude and Codex image"
ALICE = {"X-Forwarded-Email": "alice@example.test"}


@pytest.fixture
def shipped_harness_server(built_spa: None, tmp_path: Path) -> Iterator[str]:
    repo = Path(__file__).resolve().parents[3]
    plugin_dir = tmp_path / "plugin"
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            sys.executable,
            "--no-deps",
            "--target",
            str(plugin_dir),
            str(Path(__file__).parent / "shipped_harness_provider"),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    config = tmp_path / "config.yaml"
    config.write_text(
        "admins: [alice@example.test]\n"
        "sandbox:\n"
        "  provider: shipped_harness_demo\n"
        "  server_url: http://sandbox-browser-test.invalid\n"
        f"  default_profile_id: {PROFILE_ID}\n"
        "  shipped_harness_demo: {}\n"
    )
    with isolated_local_server(
        tmp_path / "server",
        extra_args=["--config", str(config)],
        cwd=tmp_path,
        env={
            "OMNIGENT_FEATURES": "sandbox_profiles",
            "OMNIGENT_LOCAL_SINGLE_USER": "0",
            "PYTHONPATH": os.pathsep.join([str(repo), str(plugin_dir)]),
        },
    ) as server:
        yield server


def _agent_ids(base: str) -> dict[str, str]:
    with httpx.Client(base_url=base, headers=ALICE, trust_env=False) as client:
        response = client.get("/v1/agents", params={"limit": 200})
        response.raise_for_status()
        body = response.json()
    agents = body.get("data", body) if isinstance(body, dict) else body
    return {agent["name"]: agent["id"] for agent in agents}


def _reveal_row(page: Page, agent_id: str) -> Locator:
    page.get_by_test_id("new-chat-landing-agent-select").click()
    expect(page.get_by_role("menu").first).to_be_visible()
    row = page.get_by_test_id(f"new-chat-landing-agent-{agent_id}")
    if row.count() == 0:
        more = page.get_by_test_id("new-chat-landing-harness-more")
        if more.count() > 0:
            more.click()
    row.wait_for(state="visible", timeout=10_000)
    return row


def _row_state(page: Page, agent_id: str) -> dict[str, Any]:
    row = _reveal_row(page, agent_id)
    row.hover()
    page.wait_for_timeout(300)
    warning = page.get_by_test_id(f"new-chat-landing-agent-warning-{agent_id}")
    tooltip = page.get_by_test_id(f"new-chat-landing-agent-tooltip-{agent_id}")
    state = {
        "disabled": row.get_attribute("aria-disabled") == "true"
        or row.get_attribute("data-disabled") is not None,
        "badge": warning.first.get_attribute("aria-label") if warning.count() else None,
        "tooltip": " ".join(tooltip.first.inner_text().split()) if tooltip.count() else None,
    }
    _close_menu(page)
    return state


def _close_menu(page: Page) -> None:
    # A row behind "more" opens a nested menu, so one Escape may close only that level.
    for _ in range(3):
        if page.get_by_role("menu").count() == 0:
            return
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)
    expect(page.get_by_role("menu")).to_have_count(0)


def test_profile_shipped_harnesses_gate_the_picker_and_create(
    page: Page, shipped_harness_server: str, tmp_path: Path
) -> None:
    base = shipped_harness_server
    evidence = Path(os.environ.get("OMNIGENT_SHIPPED_HARNESS_EVIDENCE_DIR", str(tmp_path)))
    evidence.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    agents = _agent_ids(base)
    pi_native, claude_native, codex_native = (
        agents["pi-native-ui"],
        agents["claude-native-ui"],
        agents["codex-native-ui"],
    )

    # (a) The real catalog serves the profile and the composer preselects it.
    with httpx.Client(base_url=base, headers=ALICE, trust_env=False) as client:
        listing = client.get("/v1/sandbox-profiles")
    if listing.status_code != 200 or [p["id"] for p in listing.json()["profiles"]] != [PROFILE_ID]:
        failures.append(f"catalog: {listing.status_code} {listing.text[:300]}")
    page.set_extra_http_headers(ALICE)
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.goto(base)
    page.get_by_test_id("new-chat-landing-input").fill("Run the test suite.")
    chooser = page.get_by_role("button", name=f"Sandbox profile: {PROFILE_NAME}", exact=True)
    try:
        expect(chooser).to_be_visible(timeout=15_000)
    except AssertionError:
        failures.append(
            "profile not selected; chooser reads "
            + repr(
                page.get_by_role("button", name="Sandbox profile:", exact=False).all_inner_texts()
            )
        )

    # (b) Pi can't be picked on this profile; the shipped harnesses can.
    try:
        pi_row = _row_state(page, pi_native)
        if not (
            pi_row["disabled"]
            and pi_row["badge"] == "Not installed"
            and pi_row["tooltip"]
            and "isn't installed" in pi_row["tooltip"]
            and PROFILE_NAME in pi_row["tooltip"]
        ):
            failures.append(f"Pi row should be blocked as not installed on the profile: {pi_row}")
        _reveal_row(page, pi_native)
        page.screenshot(path=evidence / "picker-pi-row.png", full_page=True, animations="disabled")
        _close_menu(page)
        for name, agent_id in (("Claude", claude_native), ("Codex", codex_native)):
            shipped = _row_state(page, agent_id)
            if shipped["disabled"] or shipped["badge"] is not None:
                failures.append(f"{name} row should stay selectable: {shipped}")
    except AssertionError as error:
        failures.append(f"picker: {str(error).splitlines()[0]}")
        _close_menu(page)

    # (c) Create refuses unshipped harnesses before anything is persisted or launched.
    profile = {
        "host_type": "managed",
        "sandbox_provider": "shipped_harness_demo",
        "sandbox_profile_id": PROFILE_ID,
        "sandbox_profile_revision": "1",
    }
    with httpx.Client(base_url=base, headers=ALICE, trust_env=False, timeout=30) as client:
        for label, body in (
            ("pi-native", {"agent_id": pi_native, **profile}),
            ("pi", {"agent_id": agents["debby"], "harness_override": "pi", **profile}),
        ):
            response = client.post("/v1/sessions", json=body)
            code = response.json().get("error", {}).get("code") if response.content else None
            if response.status_code != 412 or code != "harness_not_configured":
                failures.append(
                    f"create with {label}: {response.status_code} {response.text[:300]}"
                )
        shipped = client.post("/v1/sessions", json={"agent_id": claude_native, **profile})
        if not shipped.is_success:
            failures.append(
                f"create with claude-native: {shipped.status_code} {shipped.text[:300]}"
            )

    page.screenshot(path=evidence / "composer.png", full_page=True, animations="disabled")
    assert not failures, "\n".join(failures)
