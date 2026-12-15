"""UI journey: the Scheduled Tasks page (``/tasks``).

Covers the Scheduled Tasks page row behavior: a task row renders the
human-readable schedule SUMMARY derived client-side from the stored RRULE
(``describeSchedule``), plus a Run-now action and a relative next-run label
("Next run in Xh"). That label is a DELTA formatted from the server's
authoritative ``next_run_at`` (nextRunAt − now) — the client never recomputes
WHICH instant is next (which couldn't match the server anchor for INTERVAL>1
rules), so the old "no client-recomputed countdown" rule still holds. See
``test_scheduled_task_row_run_controls``.

Tasks are seeded through the same REST API the page consumes
(``POST /v1/scheduled-tasks``), so this asserts the real render path
end-to-end. It's LLM-free and fast: no agent turn is dispatched — the
rows are pure UI state derived from the stored rule, so the mock LLM is
never exercised.
"""

from __future__ import annotations

import re
import sqlite3
import uuid
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from tests._helpers.host import Host, isolated_host
from tests._helpers.live_server import terminate_process


def _builtin_agent_id(base_url: str, name: str) -> str:
    """Look up a built-in agent's id by name via ``GET /v1/agents``.

    A scheduled task requires a concrete ``agent_id``; the spawned server
    pre-registers ``hello_world`` via ``--agent``, so we resolve its id to
    seed tasks against it. (No agent turn ever fires — the id only has to
    reference a real agent so the create request validates.)

    :param base_url: Spawned server base URL, e.g. ``"http://127.0.0.1:51234"``.
    :param name: Built-in agent name, e.g. ``"hello_world"``.
    :returns: The agent id.
    """
    names: list[str] = []
    after: str | None = None
    with httpx.Client(base_url=base_url, timeout=10.0) as client:
        while True:
            resp = client.get("/v1/agents", params={"after": after} if after else {})
            resp.raise_for_status()
            result = resp.json()
            for agent in result["data"]:
                if agent["name"] == name:
                    return agent["id"]
                names.append(agent["name"])
            if not result["has_more"]:
                break
            after = result["last_id"]
    pytest.fail(
        f"built-in agent {name!r} not listed in /v1/agents "
        f"(got {names}) — nothing to seed a task against."
    )


def _create_task(
    base_url: str,
    agent_id: str,
    name: str,
    rrule: str,
    *,
    host_id: str | None = None,
    workspace: str | None = None,
    model_override: str | None = None,
    reasoning_effort: str | None = None,
    permission_mode: str | None = None,
) -> str:
    """Seed one scheduled task via ``POST /v1/scheduled-tasks``.

    ``model_override`` / ``reasoning_effort`` / ``permission_mode`` are optional
    so a test can seed a task carrying the overrides the create/edit dialog
    persists — used by the edit-prefill tests, where the dialog must read them
    back onto the agent picker and ``task-permission-trigger``. Left ``None``
    they are omitted from the body (the row persists null, the agent's own
    defaults).

    :returns: The created task id.
    """
    body = {
        "name": name,
        "prompt": "Do the thing.",
        "rrule": rrule,
        "agent_id": agent_id,
        "timezone": "UTC",
    }
    if host_id is not None:
        body["host_id"] = host_id
    if workspace is not None:
        body["workspace"] = workspace
    if model_override is not None:
        body["model_override"] = model_override
    if reasoning_effort is not None:
        body["reasoning_effort"] = reasoning_effort
    if permission_mode is not None:
        body["permission_mode"] = permission_mode
    resp = httpx.post(
        f"{base_url}/v1/scheduled-tasks",
        json=body,
        timeout=10.0,
    )
    resp.raise_for_status()
    return resp.json()["id"]


def _list_task_ids(base_url: str) -> set[str]:
    """The id of every scheduled task currently on the server."""
    resp = httpx.get(f"{base_url}/v1/scheduled-tasks", timeout=10.0)
    resp.raise_for_status()
    return {t["id"] for t in resp.json()["scheduled_tasks"]}


@pytest.fixture(autouse=True)
def _delete_scheduled_tasks_created_by_test(request: pytest.FixtureRequest) -> Iterator[None]:
    """Delete every scheduled task a test creates, tracked or not.

    ``live_server`` is one server for the whole pytest session, so a task a
    test forgets to track outlives it — and a fixed literal name re-created on
    a ``--reruns`` retry then collides with the leftover row under a strict
    locator. Diffing the id set before/after the test closes that gap without
    relying on each test to register what it created.
    """
    server_fixture = (
        "automations_v2_server"
        if "automations_v2_server" in request.fixturenames
        else "live_server"
    )
    live_server = request.getfixturevalue(server_fixture)
    before = _list_task_ids(live_server)
    yield
    for task_id in _list_task_ids(live_server) - before:
        with suppress(httpx.HTTPError):
            httpx.delete(
                f"{live_server}/v1/scheduled-tasks/{task_id}", timeout=10.0
            ).raise_for_status()


@contextmanager
def _online_host(
    root: Path, live_server: str, config: Mapping[str, Any] | None = None
) -> Iterator[Host]:
    """Start a real host and wait until the server lists it online."""
    with isolated_host(root, live_server, config=config) as host:
        with httpx.Client(base_url=live_server) as client:
            host.wait_online(client, timeout=90)
        yield host


@pytest.fixture
def online_host(live_server: str, tmp_path: Path) -> Iterator[Host]:
    """A connected host: the create dialog pins a new automation to one.

    Function-scoped so it is offline again by the next test, whose seeded
    unpinned tasks must still find no online host.
    """
    with _online_host(tmp_path / "host", live_server) as host:
        yield host


@pytest.fixture
def automations_v2_host(automations_v2_server: str, tmp_path: Path) -> Iterator[Host]:
    """Connect the custom-schedule journey to its explicitly enabled server."""
    with _online_host(tmp_path / "host", automations_v2_server) as host:
        yield host


@pytest.fixture
def claude_ready_host(
    live_server: str, mock_llm_server_url: str, tmp_path: Path
) -> Iterator[Host]:
    """A connected host where Claude Code is signed in, so the agent picker can select it.

    A host whose Claude Code has no credential reports it as needing sign-in,
    and the picker disables that row. A key provider pointed at the mock LLM is
    that credential; no turn runs.
    """
    providers = {
        "e2e-claude": {
            "kind": "key",
            "default": ["anthropic"],
            "anthropic": {
                "base_url": mock_llm_server_url,
                "api_key": "mock-key",
                "models": {"default": "claude-sonnet-4-20250514"},
            },
        }
    }
    with _online_host(tmp_path / "host", live_server, config={"providers": providers}) as host:
        yield host


def _row_by_name(page: Page, name: str):
    """The scheduled-task row whose title matches ``name``."""
    return page.locator('[data-testid="scheduled-task-row"]').filter(has_text=name)


def _open_automations_page(page: Page, base_url: str) -> None:
    """Open Automations and dismiss the first-visit introduction."""
    page.goto(f"{base_url}/tasks")
    intro = page.get_by_role("dialog", name="Introducing Automations")
    expect(intro).to_be_visible(timeout=30_000)
    intro.get_by_role("button", name="Maybe later").click()
    expect(intro).not_to_be_visible()


@pytest.mark.parametrize(
    "viewport", [{"width": 1440, "height": 1000}, {"width": 390, "height": 844}]
)
def test_automations_introduction_first_visit(
    page: Page, live_server: str, viewport: dict[str, int]
) -> None:
    """Walk through first-visit onboarding and keep it dismissed after a reload."""
    page.set_viewport_size(viewport)
    if viewport["width"] < 1181:
        page.goto(f"{live_server}/tasks")
    else:
        page.goto(live_server)
        page.get_by_test_id("scheduled-tasks-nav").click()
    intro = page.get_by_role("dialog", name="Introducing Automations")
    expect(intro).to_be_visible(timeout=30_000)
    expect(intro.get_by_role("listitem")).to_have_count(4)
    page.mouse.click(2, 2)
    expect(intro).to_be_visible()
    intro.get_by_role("button", name="See examples").click()
    examples = page.get_by_role("dialog", name="Example automations")
    expect(examples.get_by_role("listitem")).to_have_count(3)
    expect(examples).to_contain_text("#product-questions")
    examples.get_by_role("button", name="Back", exact=True).click()
    expect(intro.get_by_text("1 of 4 · Run on a schedule")).to_be_visible()
    for _ in range(3):
        intro.get_by_role("button", name="Next", exact=True).click()
    expect(intro.get_by_text("4 of 4 · Make it yours")).to_be_visible()
    intro.get_by_role("button", name="Done", exact=True).click()
    expect(intro).not_to_be_visible()
    expect(page.get_by_test_id("new-task-button")).to_be_focused()
    page.reload()
    expect(page.get_by_test_id("new-task-button")).to_be_visible()
    expect(intro).not_to_be_visible()
    page.get_by_role("button", name="About automations").click()
    expect(intro.get_by_text("1 of 4 · Run on a schedule")).to_be_visible()
    intro.get_by_role("button", name="Maybe later", exact=True).click()
    expect(intro).not_to_be_visible()
    expect(page.get_by_role("button", name="About automations")).to_be_focused()
    page.get_by_test_id("new-task-button").click()
    expect(page.get_by_test_id("create-scheduled-task-dialog")).to_be_visible()
    expect(intro).not_to_be_visible()


def test_scheduled_task_rows_show_schedule_summary_and_relative_next_run(
    page: Page,
    live_server: str,
) -> None:
    """Rows render the RRULE-derived schedule summary + the relative next-run label.

    Seeds three tasks whose summaries exercise the daily, weekdays, and
    hourly-with-minute (the ``describeSchedule`` hourly fix) cases, then asserts
    each row's schedule line shows the expected summary and that the armed rows
    carry the server-derived relative "Next run in …" label (a delta from the
    server's next_run_at, NOT a client-recomputed instant).
    """
    agent_id = _builtin_agent_id(live_server, "hello_world")

    # Daily at 9:00 AM → "Every day at 9:00 AM".
    daily_id = _create_task(
        live_server, agent_id, "Daily digest", "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"
    )
    # Mon–Fri at 8:00 AM → "Weekdays at 8:00 AM".
    _create_task(
        live_server,
        agent_id,
        "Weekday triage",
        "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=8;BYMINUTE=0",
    )
    # Hourly at :30 → "Hourly at :30" (the interval-1 non-zero-BYMINUTE fix).
    _create_task(live_server, agent_id, "Half-past sweep", "FREQ=HOURLY;BYMINUTE=30")

    created = httpx.get(f"{live_server}/v1/scheduled-tasks/{daily_id}", timeout=10.0)
    created.raise_for_status()
    next_run_at = created.json()["next_run_at"]
    assert next_run_at, "seeded active task should have an armed next_run_at"
    # Keep the label away from the valid "soon" state near the scheduled instant.
    page.clock.install(time=_parse_iso(next_run_at) - timedelta(hours=1))
    _open_automations_page(page, live_server)

    # All three rows render (the list query resolves against the seeded tasks).
    rows = page.locator('[data-testid="scheduled-task-row"]')
    expect(rows).to_have_count(3, timeout=30_000)

    # Each row's schedule line shows the client-derived summary text. The line
    # also carries the relative next-run suffix ("· Next run in …") for an armed
    # active task, so assert the summary is CONTAINED rather than the exact line.
    daily = _row_by_name(page, "Daily digest")
    expect(daily.get_by_test_id("task-schedule-line")).to_contain_text(
        "Every day at 9:00 AM", timeout=30_000
    )

    weekday = _row_by_name(page, "Weekday triage")
    expect(weekday.get_by_test_id("task-schedule-line")).to_contain_text("Weekdays at 8:00 AM")

    # The hourly-minute fix: interval-1 hourly with a non-zero BYMINUTE shows
    # the minute rather than a bare "Hourly".
    hourly = _row_by_name(page, "Half-past sweep")
    expect(hourly.get_by_test_id("task-schedule-line")).to_contain_text("Hourly at :30")

    # The label is relative to the server's timestamp and the controlled clock.
    expect(daily.get_by_test_id("task-next-run")).to_contain_text("Next run in", timeout=30_000)


def _parse_iso(ts: str) -> datetime:
    """Parse an ISO-8601 timestamp (tolerating a trailing ``Z``) as aware UTC."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def test_scheduled_task_next_run_label_live_ticks_without_navigation(
    page: Page,
    live_server: str,
) -> None:
    """The relative next-run label re-renders on its own as time passes.

    The label is a delta (``next_run_at − now``); ``now`` comes from the shared
    ``useNow()`` ticker (a 30s ``setInterval`` behind ``useSyncExternalStore``),
    so the displayed value must advance WITHOUT any navigation or reload as real
    time passes. A regression to the frozen-at-first-render ``now`` (the bug this
    guards) would leave the label stuck until remount.

    Determinism comes from Playwright's clock mocking. We pin the browser clock a
    known distance BEFORE the server's authoritative ``next_run_at`` (so the
    initial label is a fixed "in 40 mins"), then fast-forward the clock past many
    30s ticks and assert the SAME row's label changed to "in 5 mins" — no reload
    between the two assertions. LLM-free: the row is pure UI state, no agent turn.
    """
    agent_id = _builtin_agent_id(live_server, "hello_world")
    task_id = _create_task(live_server, agent_id, "Ticking task", "FREQ=DAILY;BYHOUR=9;BYMINUTE=0")

    # The server armed the task; read its authoritative next fire so the delta is
    # anchored to real server state rather than a hand-picked absolute time.
    created = httpx.get(f"{live_server}/v1/scheduled-tasks/{task_id}", timeout=10.0).json()
    next_run_at = created["next_run_at"]
    assert next_run_at, "seeded active task should have an armed next_run_at"
    fire = _parse_iso(next_run_at).replace(microsecond=0)

    # Pin the browser clock to 40 minutes BEFORE the fire, so the delta the label
    # formats is exactly 40 minutes → "Next run in 40 mins". Installed before
    # navigation so the SPA's first `Date.now()` (and every `useNow` read) is faked.
    page.clock.install(time=fire - timedelta(minutes=40))

    _open_automations_page(page, live_server)

    row = _row_by_name(page, "Ticking task")
    expect(row).to_be_visible(timeout=30_000)
    next_run = row.get_by_test_id("task-next-run")
    expect(next_run).to_have_text("Next run in 40 mins", timeout=30_000)

    # Advance the clock 35 minutes — past 70 of the 30s ticks — WITHOUT touching
    # navigation. The useNow() interval fires and the same element re-renders to
    # the new delta (40 − 35 = 5 minutes). If the ticker were dead, this stays
    # "in 40 mins" and the assertion fails.
    page.clock.fast_forward("35:00")
    expect(next_run).to_have_text("Next run in 5 mins", timeout=30_000)


@pytest.mark.usefixtures("claude_ready_host")
def test_scheduled_task_create_edit_modal_and_time_picker(
    page: Page,
    live_server: str,
) -> None:
    """Create/edit modal supports typed time input and the compact minute picker.

    This stays LLM-free: creating and editing scheduled tasks only exercise
    REST + client state, and no scheduled run fires.
    """
    agent_id = _builtin_agent_id(live_server, "hello_world")
    # Unique per attempt: a rerun's strict row lookup must not collide with
    # rows a failed attempt left behind.
    name_suffix = uuid.uuid4().hex[:8]
    typed_name = f"Typed time daily {name_suffix}"
    edit_name = f"Edit footer task {name_suffix}"

    _open_automations_page(page, live_server)

    page.get_by_test_id("new-task-button").click()
    expect(page.get_by_test_id("create-scheduled-task-dialog")).to_be_visible(timeout=30_000)
    expect(page.get_by_test_id("task-name-input")).to_be_focused()
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()
    page.get_by_test_id("task-name-input").fill(typed_name)
    page.get_by_test_id("task-prompt-input").fill("Summarize the day.")
    agent_trigger = _agent_picker(page)
    expect(agent_trigger).to_have_accessible_name(re.compile(r"^Claude Code\b"), timeout=30_000)
    agent_trigger.click()
    page.get_by_role("menuitem").filter(has_text="Claude Code").click()
    page.get_by_test_id("task-schedule-trigger").click()
    expect(page.get_by_test_id("schedule-preset-trigger")).to_contain_text("Every day")

    time_input = page.get_by_test_id("schedule-time")
    time_input.click()
    expect(time_input).to_be_focused()
    expect(page.get_by_test_id("schedule-time-picker-trigger")).to_have_count(0)
    expect(page.get_by_test_id("schedule-time-picker")).to_be_visible()
    time_input.press("ControlOrMeta+A")
    time_input.press_sequentially("9:37")
    assert time_input.input_value() == "9:37"
    time_input.blur()
    expect(time_input).to_have_value("09:37 AM")
    page.keyboard.press("Escape")
    expect(page.get_by_test_id("schedule-time-picker")).to_have_count(0)
    time_input.fill("9:45 AM")
    time_input.blur()
    expect(time_input).to_have_value("09:45 AM")
    # Pick an hour in the nested picker, then click the prompt: one click
    # outside both popovers closes the picker and the schedule popover together.
    time_input.click()
    picker = page.get_by_test_id("schedule-time-picker")
    expect(picker).to_be_visible()
    picker.get_by_role("listbox", name="Hours").get_by_role("option", name="10").click()
    expect(time_input).to_have_value("10:45 AM")
    expect(picker).to_be_visible()
    prompt_input = page.get_by_test_id("task-prompt-input")
    prompt_input.click()
    expect(picker).to_have_count(0)
    expect(page.get_by_test_id("schedule-fields")).to_have_count(0)
    expect(prompt_input).to_be_focused()
    page.get_by_test_id("create-scheduled-task-submit").click()

    created_row = _row_by_name(page, typed_name)
    expect(created_row).to_be_visible(timeout=30_000)
    # `to_contain_text`: the line may also carry the server next-run suffix.
    expect(created_row.get_by_test_id("task-schedule-line")).to_contain_text(
        "Every day at 10:45 AM",
        timeout=30_000,
    )

    _create_task(live_server, agent_id, edit_name, "FREQ=DAILY;BYHOUR=9;BYMINUTE=0")
    page.set_viewport_size({"width": 900, "height": 520})
    page.reload()

    edit_row = _row_by_name(page, edit_name)
    expect(edit_row).to_be_visible(timeout=30_000)
    edit_row.hover()
    edit_row.get_by_test_id("task-row-menu").click()
    page.get_by_test_id("task-edit").click()
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()

    dialog = page.get_by_test_id("create-scheduled-task-dialog")
    submit = page.get_by_test_id("create-scheduled-task-submit")
    expect(dialog).to_be_visible(timeout=30_000)
    expect(page.get_by_role("button", name="Cancel")).to_be_visible()
    expect(submit).to_be_visible()
    dialog_box = dialog.bounding_box()
    submit_box = submit.bounding_box()
    assert dialog_box is not None
    assert submit_box is not None
    assert submit_box["y"] + submit_box["height"] <= dialog_box["y"] + dialog_box["height"] + 1

    page.get_by_test_id("task-schedule-trigger").click()
    expect(time_input).to_have_value("09:00 AM")
    time_input.click()
    expect(page.get_by_test_id("schedule-time-picker")).to_be_visible()
    expect(time_input).to_be_focused()
    time_input.press("ControlOrMeta+A")
    time_input.press_sequentially("10:37")
    assert time_input.input_value() == "10:37"
    expect(page.get_by_test_id("schedule-time-picker")).to_be_visible()
    time_input.blur()
    expect(time_input).to_have_value("10:37 AM")
    page.keyboard.press("Escape")
    _close_schedule_popover(page)
    submit.click()

    expect(edit_row.get_by_test_id("task-schedule-line")).to_contain_text(
        "Every day at 10:37 AM",
        timeout=30_000,
    )


@pytest.mark.parametrize("native_ios", [False, True], ids=["browser", "ios-safe-area"])
def test_scheduled_task_row_run_controls(
    page: Page,
    live_server: str,
    native_ios: bool,
) -> None:
    """Run controls: relative next-run label, and Run now → a run is recorded.

    LLM-free. The seeded task pins no host, so a manual Run now resolves no online
    host and records a ``failed`` run. This exercises the real
    POST /v1/scheduled-tasks/{id}/run path (the ⋯-menu action) end-to-end and
    confirms the run row is written, without ever dispatching an agent turn. The
    completion pill was removed from the row UI, so completion is asserted via the
    server-side run record rather than a visible badge. The iOS case also keeps
    the confirmation toast below the status-bar safe area.
    """
    if native_ios:
        page.set_viewport_size({"width": 420, "height": 912})
        page.add_init_script("""
            window.omnigentNative = {
              kind: "ios",
              setBadgeCount: function () {},
              notify: function () { return Promise.resolve(false); },
              onNotificationActivated: function () { return function () {}; },
              onNativeInsets: function () { return function () {}; },
              onSidebarDrag: function () { return function () {}; },
              onViewModeChanged: function () { return function () {}; },
              setViewMode: function () {},
              setServerSwitcherHidden: function () {},
              setSidebarOpen: function () {},
            };
        """)
        cdp = page.context.new_cdp_session(page)
        cdp.send(
            "Emulation.setSafeAreaInsetsOverride",
            {"insets": {"top": 59, "left": 0, "bottom": 34, "right": 0}},
        )

    agent_id = _builtin_agent_id(live_server, "hello_world")
    scheduled_time = datetime.now(UTC) + timedelta(hours=2)
    task_id = _create_task(
        live_server,
        agent_id,
        "Run-now target",
        f"FREQ=DAILY;BYHOUR={scheduled_time.hour};BYMINUTE={scheduled_time.minute}",
    )

    _open_automations_page(page, live_server)
    row = _row_by_name(page, "Run-now target")
    expect(row).to_be_visible(timeout=30_000)

    # Relative next-run renders for an armed active task — a delta off the
    # server's next_run_at ("Next run in …"), not a client-recomputed instant.
    expect(row.get_by_test_id("task-next-run")).to_contain_text("Next run in", timeout=30_000)

    # No run has fired yet → the run history is empty.
    empty = httpx.get(f"{live_server}/v1/scheduled-tasks/{task_id}/runs", timeout=10.0)
    assert empty.json()["runs"] == []

    # Trigger Run now from the ⋯ menu.
    row.hover()
    row.get_by_test_id("task-row-menu").click()
    page.get_by_test_id("task-run-now").click()

    toast = page.get_by_test_id("toast")
    expect(toast).to_contain_text("Run triggered, it will start shortly")
    if native_ios:
        expect(toast).to_have_attribute("data-mounted", "true")
        minimum_toast_top = 59 + 16 - 1
        page.wait_for_function(
            """expectedTop => {
              const toast = document.querySelector('[data-testid="toast"]');
              return toast !== null && toast.getBoundingClientRect().top >= expectedTop;
            }""",
            arg=minimum_toast_top,
            timeout=5_000,
        )
        toast_box = toast.bounding_box()
        assert toast_box is not None
        assert toast_box["y"] >= minimum_toast_top, (
            f"toast starts at y={toast_box['y']:.0f}, inside the 59px status-bar "
            "safe area or without its normal 16px gap"
        )
        assert toast_box["y"] + toast_box["height"] <= 912

    # The manual fire runs through the shared fire path and records a run row.
    # With no online host it resolves to a ``failed`` run. Poll the history until
    # the background fire lands (the POST returns 202 before the run is written).
    def _has_failed_run() -> bool:
        runs = httpx.get(f"{live_server}/v1/scheduled-tasks/{task_id}/runs", timeout=10.0).json()[
            "runs"
        ]
        return len(runs) == 1 and runs[0]["status"] == "failed"

    deadline = 0
    while not _has_failed_run() and deadline < 100:
        page.wait_for_timeout(200)
        deadline += 1
    assert _has_failed_run(), "Run now did not record a failed run within the timeout"


# ── Model + reasoning-effort selectors (PR #3331) ──────────────────────────
#
# The create/edit dialog renders a Model|Effort row (ModelEffortFields) that is
# CAPABILITY-GATED on the selected agent: shown for a native coding agent that
# carries the model/effort surface (Claude Code — the `permissionMode`
# capability), hidden for agents without it (Codex, plain-SDK agents). Both
# controls default to a "Default" sentinel; on CREATE a Default control is
# omitted from the body (agent defaults apply), and a concrete pick sends
# `model_override` / `reasoning_effort`. On EDIT the controls prefill from the
# loaded task. These tests are LLM-free like the sibling ones: they exercise
# only the create/edit dialog, REST, and the rendered row — no agent turn fires.


def _agent_picker(page: Page) -> Locator:
    """The automation dialog's agent picker trigger, named "<agent>, Model …, Effort …"."""
    return page.get_by_test_id("task-agent-picker").get_by_test_id("new-chat-landing-agent-select")


def _open_agent_config(page: Page, agent_id: str) -> None:
    """Open the picker's Models / Effort flyout through the selected agent's Edit link."""
    _agent_picker(page).click()
    page.get_by_test_id(f"new-chat-landing-agent-config-{agent_id}").click()
    expect(page.get_by_test_id("task-agent-models")).to_be_visible()


def _close_schedule_popover(page: Page) -> None:
    """Dismiss the schedule popover once its nested pickers have unmounted.

    Escape closes only the topmost layer, so a nested menu still animating out
    would otherwise absorb it.
    """
    expect(page.get_by_role("listbox")).to_have_count(0)
    expect(page.get_by_role("menu")).to_have_count(0)
    fields = page.get_by_test_id("schedule-fields")
    popover = page.locator('[data-slot="popover-content"]').filter(has=fields)
    expect(popover).to_be_visible()
    expect(popover).to_have_attribute("data-state", "open")
    # Escape must wait for the popover to settle, or it can reach the dialog.
    page.wait_for_function(
        """() => {
          const popover = document.querySelector('[data-testid="schedule-fields"]')
            ?.closest('[data-slot="popover-content"]');
          return popover?.dataset.state === 'open' && popover.getAnimations().every(
            animation => animation.playState === 'finished' || animation.playState === 'idle'
          );
        }""",
        timeout=5_000,
    )
    page.keyboard.press("Escape")
    expect(fields).to_have_count(0)
    dialog = page.get_by_test_id("create-scheduled-task-dialog")
    expect(dialog).to_be_visible()
    expect(dialog).to_have_attribute("data-state", "open")


def _open_create_dialog(page: Page) -> None:
    """Open the New-automation dialog and confirm Claude Code is the pick.

    The picker auto-selects the first agent (Claude Code, sortRank 10) on open,
    so its model/effort settings are available without any explicit selection —
    this just asserts that default holds before a test reads them. Mirrors the
    setup in ``test_scheduled_task_create_edit_modal_and_time_picker``.

    :param page: Playwright page already navigated to ``/tasks``.
    """
    page.get_by_test_id("new-task-button").click()
    expect(page.get_by_test_id("create-scheduled-task-dialog")).to_be_visible(timeout=30_000)
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()
    expect(_agent_picker(page)).to_have_accessible_name(
        re.compile(r"^Claude Code\b"), timeout=30_000
    )


def _pick_select_option(page: Page, trigger_test_id: str, option_label: str) -> None:
    """Open a Radix ``Select`` by its trigger test-id and click an option.

    Selects portal their listbox OUTSIDE the dialog, but the dialog's dismiss
    guard (``handleSelectOpenChange``) keeps it open across the open/pick, so
    this never closes the modal. Radix items expose ``role="option"``; ``exact``
    keeps a short label from matching a longer one.

    :param page: Playwright page with the create/edit dialog open.
    :param trigger_test_id: E.g. ``"task-permission-trigger"``.
    :param option_label: The exact rendered option label, e.g. ``"Accept edits"``.
    """
    page.get_by_test_id(trigger_test_id).click()
    page.get_by_role("option", name=option_label, exact=True).click()


@pytest.mark.usefixtures("automations_v2_host")
def test_scheduled_task_custom_schedule_round_trip(page: Page, automations_v2_server: str) -> None:
    """Inline custom rows preserve recurrence, timezone and ending limits across edits."""
    name = f"Custom schedule {uuid.uuid4().hex[:8]}"
    _open_automations_page(page, automations_v2_server)
    _open_create_dialog(page)
    page.get_by_test_id("task-name-input").fill(name)
    page.get_by_test_id("task-prompt-input").fill("Summarize the day.")
    page.get_by_test_id("task-schedule-trigger").click()
    page.get_by_test_id("schedule-preset-option-custom").click()
    expect(page.get_by_role("button", name="Apply", exact=True)).to_have_count(0)
    page.get_by_label("Repeat every", exact=True).fill("2")
    _pick_select_option(page, "custom-freq-trigger", "Monthly")
    page.get_by_test_id("custom-freq-trigger").click()
    expect(page.get_by_role("listbox")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.get_by_role("listbox")).to_have_count(0)
    expect(page.get_by_label("Repeat every", exact=True)).to_have_value("2")
    expect(page.get_by_test_id("create-scheduled-task-dialog")).to_be_visible()
    page.get_by_role("button", name="Days of the month", exact=True).click()
    days = page.get_by_role("group", name="Days of the month")
    days.get_by_role("button", name="15", exact=True).click()
    page.keyboard.press("Escape")
    expect(days).to_have_count(0)
    expect(page.get_by_role("button", name="Days of the month", exact=True)).to_have_text("1, 15")
    page.get_by_test_id("schedule-time").fill("23:37")
    expect(page.get_by_test_id("schedule-time-picker")).to_have_count(0)

    page.get_by_test_id("task-timezone-trigger").click()
    zones = page.get_by_role("menu")
    zones.hover()
    page.mouse.wheel(0, 400)
    page.wait_for_function("document.querySelector('[role=menu]').scrollTop > 0")
    page.get_by_placeholder("Search timezones…").fill("Singapore")
    page.get_by_role("menuitemradio", name="Asia/Singapore", exact=True).click()
    expect(page.get_by_test_id("task-timezone-trigger")).to_contain_text("Asia/Singapore")
    _close_schedule_popover(page)
    page.get_by_test_id("task-ending-trigger").click()
    page.get_by_role("menuitemradio", name="After", exact=True).click()
    page.get_by_label("Occurrences", exact=True).fill("4")
    page.keyboard.press("Escape")
    expect(page.get_by_role("menu")).to_have_count(0)
    page.get_by_test_id("create-scheduled-task-submit").click()
    row = _row_by_name(page, name)
    expect(row).to_be_visible(timeout=30_000)
    response = httpx.get(f"{automations_v2_server}/v1/scheduled-tasks", timeout=10.0)
    response.raise_for_status()
    task = next(task for task in response.json()["scheduled_tasks"] if task["name"] == name)
    assert task["rrule"] == "FREQ=MONTHLY;INTERVAL=2;BYMONTHDAY=1,15;BYHOUR=23;BYMINUTE=37;COUNT=4"
    assert task["timezone"] == "Asia/Singapore"

    row.hover()
    row.get_by_test_id("task-row-menu").click()
    page.get_by_test_id("task-edit").click()
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()
    page.get_by_test_id("task-schedule-trigger").click()
    expect(page.get_by_test_id("schedule-preset-trigger")).to_have_text("Custom schedule")
    expect(page.get_by_label("Repeat every", exact=True)).to_have_value("2")
    expect(page.get_by_test_id("custom-freq-trigger")).to_have_text("Monthly")
    expect(page.get_by_test_id("schedule-time")).to_have_value("11:37 PM")
    page.get_by_role("button", name="Days of the month", exact=True).click()
    expect(days.get_by_role("button", name="15", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    page.keyboard.press("Escape")
    expect(days).to_have_count(0)
    page.get_by_label("Repeat every", exact=True).fill("3")
    _close_schedule_popover(page)
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.get_by_test_id("create-scheduled-task-dialog")).to_have_count(0)
    row.get_by_test_id("task-row-menu").click()
    page.get_by_test_id("task-edit").click()
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()
    page.get_by_test_id("task-schedule-trigger").click()
    expect(page.get_by_label("Repeat every", exact=True)).to_have_value("2")
    _close_schedule_popover(page)
    page.get_by_test_id("task-ending-trigger").click()
    page.get_by_role("menuitemradio", name="On date", exact=True).click()
    end_date = f"{datetime.now(UTC).year + 2}-06-10"
    page.get_by_label("End date", exact=True).fill(end_date)
    page.keyboard.press("Escape")
    expect(page.get_by_role("menu")).to_have_count(0)
    page.get_by_test_id("create-scheduled-task-submit").click()
    expect(page.get_by_test_id("create-scheduled-task-dialog")).to_be_hidden()
    response = httpx.get(f"{automations_v2_server}/v1/scheduled-tasks/{task['id']}", timeout=10.0)
    response.raise_for_status()
    assert response.json()["rrule"] == (
        "FREQ=MONTHLY;INTERVAL=2;BYMONTHDAY=1,15;BYHOUR=23;BYMINUTE=37;"
        f"UNTIL={end_date.replace('-', '')}T155959Z"
    )
    assert response.json()["timezone"] == "Asia/Singapore"


def test_scheduled_task_model_effort_controls_visible_for_capable_agent(
    page: Page,
    live_server: str,
) -> None:
    """Claude Code offers model, effort, and permission settings; a new task starts on Auto."""
    _open_automations_page(page, live_server)
    _open_create_dialog(page)

    expect(page.get_by_test_id("task-permission-trigger")).to_have_text("Auto")
    _open_agent_config(page, _builtin_agent_id(live_server, "claude-native-ui"))
    expect(page.get_by_test_id("task-agent-efforts")).to_be_visible()
    expect(page.get_by_test_id("task-agent-model-default")).to_have_attribute(
        "aria-checked", "true"
    )
    expect(page.get_by_test_id("task-agent-effort-default")).to_have_attribute(
        "aria-checked", "true"
    )


@pytest.mark.parametrize(
    ("agent_name", "has_settings"),
    [("codex-native-ui", True), ("hello_world", False)],
)
def test_scheduled_task_settings_follow_harness_capabilities(
    page: Page,
    live_server: str,
    agent_name: str,
    has_settings: bool,
) -> None:
    """Codex exposes model/permission settings; a plain SDK agent uses its defaults."""
    agent_id = _builtin_agent_id(live_server, agent_name)
    task_name = f"{agent_name} daily"
    _create_task(live_server, agent_id, task_name, "FREQ=DAILY;BYHOUR=9;BYMINUTE=0")

    _open_automations_page(page, live_server)
    row = _row_by_name(page, task_name)
    expect(row).to_be_visible(timeout=30_000)
    row.hover()
    row.get_by_test_id("task-row-menu").click()
    page.get_by_test_id("task-edit").click()
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()

    dialog = page.get_by_test_id("create-scheduled-task-dialog")
    expect(dialog).to_be_visible(timeout=30_000)
    agent_trigger = _agent_picker(page)
    permission_trigger = page.get_by_test_id("task-permission-trigger")
    if has_settings:
        # With no pinned host/catalog, Codex cannot advertise model-specific efforts.
        expect(agent_trigger).to_have_accessible_name("Codex, Model Default", timeout=30_000)
        expect(permission_trigger).to_have_text("Default permissions")
    else:
        expect(agent_trigger).to_be_enabled(timeout=30_000)
        expect(agent_trigger).not_to_have_accessible_name(re.compile(r"\bModel\b"))
        expect(permission_trigger).to_have_count(0)


def test_scheduled_task_create_persists_model_and_effort(
    page: Page,
    live_server: str,
    claude_ready_host: Host,
) -> None:
    """Persist a model from the host's actual catalog and an explicit effort."""
    _open_automations_page(page, live_server)
    catalog_url = (
        f"{live_server}/v1/hosts/{claude_ready_host.host_id}/harnesses/claude-native/model-options"
    )
    with page.expect_response(catalog_url) as catalog_response:
        _open_create_dialog(page)
    response = catalog_response.value
    assert response.ok, response.text()
    options = response.json()["models"]
    assert options, "The configured mock host must expose a model"
    selected_model = options[0]

    page.get_by_test_id("task-name-input").fill("Model effort create")
    page.get_by_test_id("task-prompt-input").fill("Summarize the day.")
    _open_agent_config(page, _builtin_agent_id(live_server, "claude-native-ui"))
    model_choice = page.get_by_test_id(f"task-agent-model-{selected_model['id']}")
    effort_choice = page.get_by_test_id("task-agent-effort-high")
    model_choice.click()
    effort_choice.click()
    expect(model_choice).to_have_attribute("aria-checked", "true")
    expect(effort_choice).to_have_attribute("aria-checked", "true")
    page.keyboard.press("Escape")
    expect(page.get_by_role("menu")).to_have_count(0)
    page.get_by_test_id("create-scheduled-task-submit").click()

    expect(_row_by_name(page, "Model effort create")).to_be_visible(timeout=30_000)
    tasks = httpx.get(f"{live_server}/v1/scheduled-tasks", timeout=10.0).json()["scheduled_tasks"]
    created = next(t for t in tasks if t["name"] == "Model effort create")
    assert created["host_id"] == claude_ready_host.host_id, created
    assert created["model_override"] == selected_model["id"], created
    assert created["reasoning_effort"] == "high", created


@pytest.mark.usefixtures("online_host")
def test_scheduled_task_create_default_omits_model_and_effort(
    page: Page,
    live_server: str,
) -> None:
    """Leaving both controls on 'Default' persists null model/effort.

    A create that never touches the model/effort controls must omit both fields
    so the row inherits the agent's configured model + effort. Confirms the
    "Default" sentinel maps to a null override (not the literal sentinel string).
    """
    _open_automations_page(page, live_server)
    _open_create_dialog(page)

    page.get_by_test_id("task-name-input").fill("Default model effort")
    page.get_by_test_id("task-prompt-input").fill("Summarize the day.")
    # Controls left on their default "Default" sentinel — no pick.
    page.get_by_test_id("create-scheduled-task-submit").click()

    expect(_row_by_name(page, "Default model effort")).to_be_visible(timeout=30_000)
    tasks = httpx.get(f"{live_server}/v1/scheduled-tasks", timeout=10.0).json()["scheduled_tasks"]
    created = next(t for t in tasks if t["name"] == "Default model effort")
    assert created["model_override"] is None, created
    assert created["reasoning_effort"] is None, created


def test_scheduled_task_edit_prefills_model_and_effort(
    page: Page,
    live_server: str,
) -> None:
    """The edit dialog prefills the Model/Effort settings from the loaded task.

    Seeds a Claude Code task carrying ``model_override="opus"`` +
    ``reasoning_effort="high"``, opens its Edit dialog, and asserts the agent
    picker names the stored picks ("Opus" / "High"), not the "Default"
    sentinel — the round-trip the create test's persistence feeds into.
    """
    claude_agent_id = _builtin_agent_id(live_server, "claude-native-ui")
    _create_task(
        live_server,
        claude_agent_id,
        "Prefill target",
        "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        model_override="opus",
        reasoning_effort="high",
    )

    _open_automations_page(page, live_server)
    row = _row_by_name(page, "Prefill target")
    expect(row).to_be_visible(timeout=30_000)
    row.hover()
    row.get_by_test_id("task-row-menu").click()
    page.get_by_test_id("task-edit").click()
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()

    dialog = page.get_by_test_id("create-scheduled-task-dialog")
    expect(dialog).to_be_visible(timeout=30_000)
    expect(_agent_picker(page)).to_have_accessible_name(
        "Claude Code, Model Opus, Effort High", timeout=30_000
    )


def test_scheduled_task_edit_switches_the_harness(
    page: Page,
    live_server: str,
) -> None:
    """The edit dialog can rebind an existing automation to another harness.

    Seeds a Codex task, switches it to Claude Code through the edit dialog's
    picker, and asserts the PERSISTED ``agent_id`` changed on the SAME task id —
    the whole point, since recreating the task would mint a new id and drop its
    run history. (The route tests cover what a switch does to the per-agent
    settings stored beside the binding.)
    """
    codex_agent_id = _builtin_agent_id(live_server, "codex-native-ui")
    claude_agent_id = _builtin_agent_id(live_server, "claude-native-ui")
    task_name = f"Switch me {uuid.uuid4().hex[:8]}"
    task_id = _create_task(
        live_server,
        codex_agent_id,
        task_name,
        "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
    )

    _open_automations_page(page, live_server)
    row = _row_by_name(page, task_name)
    expect(row).to_be_visible(timeout=30_000)
    row.hover()
    row.get_by_test_id("task-row-menu").click()
    page.get_by_test_id("task-edit").click()
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()

    dialog = page.get_by_test_id("create-scheduled-task-dialog")
    expect(dialog).to_be_visible(timeout=30_000)
    agent_trigger = _agent_picker(page)
    # Seeded from the task's own agent, not the first listed one.
    expect(agent_trigger).to_have_accessible_name(re.compile(r"^Codex\b"), timeout=30_000)
    agent_trigger.click()
    expect(agent_trigger).to_have_attribute("aria-expanded", "true")
    expect(page.get_by_role("menuitem", name="Codex", exact=True)).to_be_focused()
    page.get_by_role("menuitem").filter(has_text="Claude Code").click()
    expect(agent_trigger).to_have_accessible_name(re.compile(r"^Claude Code\b"))
    page.get_by_test_id("create-scheduled-task-submit").click()

    expect(dialog).to_be_hidden(timeout=30_000)
    task = httpx.get(f"{live_server}/v1/scheduled-tasks/{task_id}", timeout=10.0).json()
    assert task["agent_id"] == claude_agent_id, task
    assert task["id"] == task_id, task


# ── Permission-mode selector ───────────────────────────────────────────────
# Claude Code's picker offers every launch mode, including ``dontAsk`` and
# ``bypassPermissions``; "Default" omits ``permission_mode``. LLM-free: these
# exercise only the dialog, REST, and the rendered row.


@pytest.mark.usefixtures("online_host")
def test_scheduled_task_create_persists_permission_mode(
    page: Page,
    live_server: str,
) -> None:
    """Picking a Permission mode on create persists it via the API.

    Opens the create dialog on Claude Code, picks "Accept edits" through the
    ``task-permission-trigger`` select, submits, then reads the created row back
    from ``GET /v1/scheduled-tasks`` and asserts its ``permission_mode`` is the
    persisted pick (``"acceptEdits"`` — the wire value behind the "Accept edits"
    label).
    """
    _open_automations_page(page, live_server)
    _open_create_dialog(page)

    page.get_by_test_id("task-name-input").fill("Permission create")
    page.get_by_test_id("task-prompt-input").fill("Summarize the day.")
    _pick_select_option(page, "task-permission-trigger", "Accept edits")
    expect(page.get_by_test_id("task-permission-trigger")).to_have_text("Accept edits")
    page.get_by_test_id("create-scheduled-task-submit").click()

    expect(_row_by_name(page, "Permission create")).to_be_visible(timeout=30_000)
    tasks = httpx.get(f"{live_server}/v1/scheduled-tasks", timeout=10.0).json()["scheduled_tasks"]
    created = next(t for t in tasks if t["name"] == "Permission create")
    assert created["permission_mode"] == "acceptEdits", created


@pytest.mark.usefixtures("online_host")
def test_scheduled_task_create_default_omits_permission_mode(
    page: Page,
    live_server: str,
) -> None:
    """Picking 'Default' in the Permission control persists a null mode.

    A new automation starts on an auto-approve mode; choosing Default must omit
    the field so the row inherits the agent's configured mode. Confirms the
    "Default" sentinel maps to a null override, not the literal sentinel string.
    """
    _open_automations_page(page, live_server)
    _open_create_dialog(page)

    page.get_by_test_id("task-name-input").fill("Default permission")
    page.get_by_test_id("task-prompt-input").fill("Summarize the day.")
    _pick_select_option(page, "task-permission-trigger", "Default")
    page.get_by_test_id("create-scheduled-task-submit").click()

    expect(_row_by_name(page, "Default permission")).to_be_visible(timeout=30_000)
    tasks = httpx.get(f"{live_server}/v1/scheduled-tasks", timeout=10.0).json()["scheduled_tasks"]
    created = next(t for t in tasks if t["name"] == "Default permission")
    assert created["permission_mode"] is None, created


def test_scheduled_task_edit_prefills_permission_mode(
    page: Page,
    live_server: str,
) -> None:
    """The edit dialog prefills the Permission control from the loaded task.

    Seeds a Claude Code task carrying ``permission_mode="bypassPermissions"`` (a
    launch-only mode, valid for automations), opens its Edit dialog, and asserts
    ``task-permission-trigger`` renders the stored pick ("Bypass permissions"),
    not the "Default" sentinel.
    """
    claude_agent_id = _builtin_agent_id(live_server, "claude-native-ui")
    _create_task(
        live_server,
        claude_agent_id,
        "Permission prefill",
        "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        permission_mode="bypassPermissions",
    )

    _open_automations_page(page, live_server)
    row = _row_by_name(page, "Permission prefill")
    expect(row).to_be_visible(timeout=30_000)
    row.hover()
    row.get_by_test_id("task-row-menu").click()
    page.get_by_test_id("task-edit").click()
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()

    dialog = page.get_by_test_id("create-scheduled-task-dialog")
    expect(dialog).to_be_visible(timeout=30_000)
    expect(page.get_by_test_id("task-permission-trigger")).to_have_text("Bypass permissions")


@pytest.mark.usefixtures("online_host")
def test_scheduled_task_create_persists_continuing_one_session(
    page: Page,
    live_server: str,
) -> None:
    """Choosing "Continue in the same session" on create persists the session mode."""
    _open_automations_page(page, live_server)
    _open_create_dialog(page)

    page.get_by_test_id("task-name-input").fill("Continue create")
    page.get_by_test_id("task-prompt-input").fill("Continue the log.")
    page.get_by_test_id("task-session-mode-trigger").click()
    page.get_by_role("menuitemradio", name="Continue one session", exact=True).click()
    expect(page.get_by_test_id("task-session-mode-trigger")).to_have_text("Continue one session")
    page.get_by_test_id("create-scheduled-task-submit").click()

    expect(_row_by_name(page, "Continue create")).to_be_visible(timeout=30_000)
    tasks = httpx.get(f"{live_server}/v1/scheduled-tasks", timeout=10.0).json()["scheduled_tasks"]
    created = next(t for t in tasks if t["name"] == "Continue create")
    assert (created["session_mode"], created["session_id"]) == ("continue", None), created


@pytest.mark.usefixtures("automations_v2_host")
@pytest.mark.parametrize(
    "entry", ["preview", "templates", "new-automation", "new-automation-mobile"]
)
def test_scheduled_task_trigger_template_creates_polling_manager_task(
    page: Page,
    automations_v2_server: str,
    entry: str,
) -> None:
    """Create from the galleries or trigger selector and reopen both editors."""
    live_server = automations_v2_server
    name = f"Jira trigger {uuid.uuid4().hex[:8]}"
    scope = "ES, OPS" if entry == "templates" else "ES"
    project_query = 'project in ("ES", "OPS")' if entry == "templates" else 'project = "ES"'
    mobile = entry in {"preview", "new-automation-mobile"}
    page.set_viewport_size({"width": 390 if mobile else 1280, "height": 900})
    _open_automations_page(page, live_server)
    if entry == "templates":
        page.set_viewport_size({"width": 1280, "height": 650})
        heading = page.get_by_role("heading", name="Automations", exact=True)
        original_heading = heading.bounding_box()
        assert original_heading is not None
        page.get_by_role("tab", name="Templates", exact=True).click()
        expect(page).to_have_url(f"{live_server}/tasks?view=templates")
        expect(page.get_by_role("region", name="Automation templates")).to_be_visible()
        template_heading = heading.bounding_box()
        assert template_heading is not None
        assert template_heading["x"] == original_heading["x"]
        assert template_heading["y"] == original_heading["y"]
        templates_tab = page.get_by_role("tab", name="Templates", exact=True)
        yours_tab = page.get_by_role("tab", name="Your automations", exact=True)
        expect(templates_tab).to_have_css("outline-style", "none")
        page.keyboard.press("ArrowLeft")
        expect(yours_tab).to_be_focused()
        expect(yours_tab).to_have_attribute("aria-selected", "true")
        expect(yours_tab).to_have_css("outline-style", "solid")
        page.keyboard.press("ArrowRight")
        expect(templates_tab).to_be_focused()
        expect(templates_tab).to_have_attribute("aria-selected", "true")
        expect(templates_tab).to_have_css("outline-style", "solid")
        templates_tab.click()
        expect(templates_tab).to_have_css("outline-style", "none")
        page.keyboard.press("Shift+Tab")
        expect(page.get_by_test_id("new-task-button")).to_be_focused()
        page.keyboard.press("Tab")
        expect(templates_tab).to_be_focused()
        expect(templates_tab).to_have_css("outline-style", "solid")
        page.get_by_role("tab", name="Your automations", exact=True).click()
        expect(yours_tab).to_have_css("outline-style", "none")
        expect(page).to_have_url(f"{live_server}/tasks")
        page.go_back()
        expect(page).to_have_url(f"{live_server}/tasks?view=templates")
        page.reload()
        expect(page.get_by_role("tab", name="Templates", exact=True)).to_have_attribute(
            "aria-selected", "true"
        )
    if entry.startswith("new-automation"):
        if mobile:
            page.get_by_role("tab", name="Templates", exact=True).click()
        page.get_by_test_id("new-task-button").click()
        expect(page.get_by_label("Trigger type", exact=True)).to_have_text("Schedule")
        expect(page.get_by_test_id("task-schedule-trigger")).to_be_visible()
        page.get_by_test_id("task-prompt-input").fill("Triage the incoming item.")
        _pick_select_option(page, "task-trigger-type", "Slack")
        expect(page.get_by_test_id("task-trigger-instructions")).to_have_value(
            "Triage the incoming item."
        )
        page.get_by_test_id("task-trigger-scope").fill("support")
        _pick_select_option(page, "task-trigger-type", "Schedule")
        expect(page.get_by_test_id("task-schedule-trigger")).to_be_visible()
        _pick_select_option(page, "task-trigger-type", "Slack")
        expect(page.get_by_test_id("task-trigger-scope")).to_have_value("support")
        _pick_select_option(page, "task-trigger-type", "Jira")
    else:
        page.get_by_test_id("suggestion-trigger-jira").click()
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()
    expect(page.get_by_test_id("task-name-input")).to_have_value("Jira tickets")
    expect(page.get_by_label("Trigger type", exact=True)).to_have_text("Jira")
    expect(page.get_by_test_id("create-scheduled-task-dialog")).to_be_visible(timeout=30_000)
    page.get_by_test_id("task-name-input").fill(name)
    expect(page.get_by_test_id("task-trigger-scope-operator")).to_have_text("equals")
    if entry == "templates":
        _pick_select_option(page, "task-trigger-scope-operator", "in")
    page.get_by_test_id("task-trigger-scope").fill(scope)
    page.get_by_test_id("task-trigger-add-condition").click()
    page.get_by_test_id("task-trigger-condition-0-value").fill("omnigent")
    page.get_by_role("tab", name="Instructions", exact=True).click()
    page.get_by_test_id("task-trigger-instructions").fill("Triage the ticket.")
    page.get_by_test_id("create-scheduled-task-submit").click()

    expect(page.get_by_test_id("create-scheduled-task-dialog")).not_to_be_visible()
    if entry in {"templates", "new-automation-mobile"}:
        page.get_by_role("tab", name="Your automations", exact=True).click()
    expect(_row_by_name(page, name)).to_be_visible(timeout=30_000)
    tasks = httpx.get(f"{live_server}/v1/scheduled-tasks", timeout=10.0).json()["scheduled_tasks"]
    created = next(t for t in tasks if t["name"] == name)
    assert created["session_mode"] == "continue", created
    projects = httpx.get(f"{live_server}/v1/projects", timeout=10).json()["data"]
    automation_projects = [p for p in projects if p["name"] == "Omnigent Automation"]
    assert len(automation_projects) == 1
    assert created["project_id"] == automation_projects[0]["id"]
    expect(_row_by_name(page, name)).to_contain_text("Runs when new items match")
    expect(_row_by_name(page, name).get_by_test_id("task-next-run")).to_have_count(0)
    # The prompt's details are covered by the dialog and renderer tests.
    assert f'({project_query} AND labels = "omnigent")' in created["prompt"], created
    expect(page.get_by_role("region", name="Suggested Automations")).to_be_visible()
    if entry.startswith("new-automation"):
        return

    row = _row_by_name(page, name)
    row.get_by_test_id("task-row-menu").click()
    page.get_by_test_id("task-edit").click()
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()
    # The edit dialog reopens the trigger form from the prompt's header.
    instructions = page.get_by_test_id("task-trigger-instructions")
    condition = page.get_by_test_id("task-trigger-condition-0-value")
    expect(page.get_by_test_id("schedule-preset-trigger")).to_have_count(0)
    expect(page.get_by_test_id("task-trigger-cadence")).to_have_count(0)
    expect(page.get_by_test_id("task-trigger-scope")).to_have_value(scope)
    expect(condition).to_have_value("omnigent")
    expect(instructions).to_have_value("Triage the ticket.")
    expect(page.get_by_role("button", name="System prompt", exact=True)).to_have_count(0)
    expect(page.get_by_test_id("task-trigger-preview")).to_have_count(0)
    page.get_by_role("tab", name="Instructions", exact=True).click()
    instructions.fill("Investigate the ticket and propose a fix.")
    page.get_by_test_id("create-scheduled-task-submit").click()
    expect(page.get_by_role("dialog")).to_have_count(0)
    saved = httpx.get(f"{live_server}/v1/scheduled-tasks/{created['id']}", timeout=10).json()
    assert saved["prompt"].startswith("<!-- omnigent-trigger v1 "), saved
    assert "Investigate the ticket and propose a fix." in saved["prompt"], saved
    assert "Triage the ticket." not in saved["prompt"], saved

    row.get_by_test_id("task-row-open").click()
    expect(page.get_by_test_id("task-detail-prompt")).to_have_text(
        "Investigate the ticket and propose a fix."
    )
    expect(page.get_by_role("button", name="System prompt", exact=True)).to_have_count(0)
    page.get_by_test_id("task-detail-edit").click()
    expect(instructions).to_have_value("Investigate the ticket and propose a fix.")
    condition.fill("triage")
    page.get_by_test_id("create-scheduled-task-submit").click()
    expect(page.get_by_role("dialog")).to_have_count(0)
    updated = httpx.get(f"{live_server}/v1/scheduled-tasks/{created['id']}", timeout=10).json()
    assert 'labels = "triage"' in updated["prompt"], updated
    assert 'labels = "omnigent"' not in updated["prompt"], updated
    page.get_by_test_id("task-detail-edit").click()
    expect(condition).to_have_value("triage")
    page.get_by_role("button", name="Cancel", exact=True).click()
    page.goto(f"{live_server}/tasks")
    page.get_by_test_id("suggestion-trigger-slack").click()
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()
    expect(page.get_by_test_id("task-name-input")).to_have_value("Slack messages")
    expect(page.get_by_test_id("task-trigger-scope-operator")).to_have_text("equals")
    expect(page.get_by_test_id("task-trigger-scope")).to_have_attribute(
        "placeholder", "eng-support"
    )
    _pick_select_option(page, "task-trigger-scope-operator", "in")
    expect(page.get_by_test_id("task-trigger-scope")).to_have_attribute(
        "placeholder", "eng-support, bugs"
    )
    expect(page.locator("[role='listbox']")).to_have_count(0)
    expect(page.get_by_test_id("schedule-preset-trigger")).to_have_count(0)
    expect(page.get_by_test_id("task-trigger-cadence")).to_have_count(0)
    page.get_by_test_id("task-trigger-scope").fill("#support")
    page.get_by_role("tab", name="Instructions", exact=True).click()
    page.get_by_test_id("task-trigger-instructions").fill("Summarize new messages.")
    # The rendered prompt is never shown or editable as text.
    expect(page.get_by_test_id("task-trigger-preview")).to_have_count(0)
    expect(page.get_by_test_id("task-trigger-edit-as-prompt")).to_have_count(0)
    page.get_by_role("button", name="Cancel", exact=True).click()


@pytest.mark.min_server_version("0.24.0")
@pytest.mark.usefixtures("automations_v2_host")
def test_editing_a_trigger_keeps_its_withheld_rule(
    page: Page,
    automations_v2_server: str,
    automations_v2_server_dir: Path,
) -> None:
    """Saving a trigger's edits leaves the rule the API withholds as it was saved."""
    live_server = automations_v2_server
    name = f"Weekday trigger {uuid.uuid4().hex[:8]}"
    page.set_viewport_size({"width": 390, "height": 900})
    _open_automations_page(page, live_server)
    page.get_by_test_id("suggestion-trigger-jira").click()
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()
    expect(page.get_by_test_id("create-scheduled-task-dialog")).to_be_visible(timeout=30_000)
    page.get_by_test_id("task-name-input").fill(name)
    page.get_by_test_id("task-trigger-scope").fill("ES")
    page.get_by_role("tab", name="Instructions", exact=True).click()
    page.get_by_test_id("task-trigger-instructions").fill("Triage the ticket.")
    page.get_by_test_id("create-scheduled-task-submit").click()
    expect(page.get_by_test_id("create-scheduled-task-dialog")).not_to_be_visible()
    expect(_row_by_name(page, name)).to_be_visible(timeout=30_000)
    tasks = httpx.get(f"{live_server}/v1/scheduled-tasks", timeout=10.0).json()["scheduled_tasks"]
    task = next(t for t in tasks if t["name"] == name)
    url = f"{live_server}/v1/scheduled-tasks/{task['id']}"
    try:
        assert task["rrule"] is None, task
        # A weekday rule an agent might save for the trigger, which the form never builds.
        weekday_rule = "FREQ=MINUTELY;INTERVAL=10;BYDAY=MO,TU,WE,TH,FR"
        httpx.patch(url, json={"rrule": weekday_rule}, timeout=10).raise_for_status()
        _row_by_name(page, name).get_by_test_id("task-row-menu").click()
        page.get_by_test_id("task-edit").click()
        page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()
        expect(page.get_by_test_id("task-trigger-schedule-replacement")).to_have_count(0)
        page.get_by_role("tab", name="Instructions", exact=True).click()
        page.get_by_test_id("task-trigger-instructions").fill("Investigate the ticket.")
        page.get_by_test_id("create-scheduled-task-submit").click()
        expect(page.get_by_role("dialog")).to_have_count(0)

        saved = httpx.get(url, timeout=10).json()
        assert "Investigate the ticket." in saved["prompt"], saved
        assert saved["rrule"] is None, saved
        # Read-only, so the check can't migrate an older server's database.
        database = automations_v2_server_dir / "chat.db"
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as db:
            rows = db.execute(
                "SELECT rrule FROM scheduled_tasks WHERE id = ?", (bytes.fromhex(task["id"]),)
            ).fetchall()
        assert rows == [(weekday_rule,)]
    finally:
        httpx.delete(url, timeout=10)


def test_ten_minute_host_schedule_round_trip(
    page: Page, automations_v2_server: str, automations_v2_host: Host
) -> None:
    """Host tasks save and round-trip minute schedules in either session mode."""
    name = f"Ten minute schedule {uuid.uuid4().hex[:8]}"
    _open_automations_page(page, automations_v2_server)
    _open_create_dialog(page)
    page.get_by_test_id("task-name-input").fill(name)
    page.get_by_test_id("task-prompt-input").fill("Check for updates.")
    page.get_by_test_id("task-schedule-trigger").click()
    page.get_by_test_id("schedule-preset-option-custom").click()
    _pick_select_option(page, "custom-freq-trigger", "Minutely")
    interval = page.get_by_label("Repeat every", exact=True)
    expect(interval).to_have_value("10")
    interval.fill("9")
    expect(page.get_by_test_id("create-scheduled-task-submit")).to_be_disabled()
    interval.fill("10")
    expect(page.get_by_label("Repeat every", exact=True)).to_have_value("10")
    _close_schedule_popover(page)
    # Stop the pinned host before creation, so even a boundary cannot launch an agent.
    terminate_process(automations_v2_host.proc)
    assert automations_v2_host.proc.poll() is not None
    page.get_by_test_id("create-scheduled-task-submit").click()
    expect(page.get_by_test_id("create-scheduled-task-dialog")).to_be_hidden()
    response = httpx.get(f"{automations_v2_server}/v1/scheduled-tasks", timeout=10.0)
    response.raise_for_status()
    task = next(task for task in response.json()["scheduled_tasks"] if task["name"] == name)
    assert (task["rrule"], task["session_mode"]) == ("FREQ=MINUTELY;INTERVAL=10", "new")
    assert task["host_id"] == automations_v2_host.host_id
    assert task["session_id"] is None
    # An offline-host occurrence is harmless; pause the task before editing.
    httpx.patch(
        f"{automations_v2_server}/v1/scheduled-tasks/{task['id']}",
        json={"state": "paused"},
        timeout=10,
    ).raise_for_status()
    row = _row_by_name(page, name)
    row.hover()
    row.get_by_test_id("task-row-menu").click()
    page.get_by_test_id("task-edit").click()
    page.get_by_role("button", name="Advanced settings (optional)", exact=True).click()
    page.get_by_test_id("task-schedule-trigger").click()
    expect(page.get_by_label("Repeat every", exact=True)).to_have_value("10")
    _close_schedule_popover(page)
    page.get_by_test_id("task-session-mode-trigger").click()
    page.get_by_role("menuitemradio", name="Continue one session", exact=True).click()
    page.get_by_test_id("task-schedule-trigger").click()
    expect(page.get_by_label("Repeat every", exact=True)).to_have_value("10")
    expect(page.get_by_test_id("schedule-preset-trigger")).to_have_text("Interval")
    schedule_fields = page.get_by_test_id("schedule-fields")
    expect(schedule_fields.get_by_text("minutes", exact=True)).to_be_visible()
    _close_schedule_popover(page)
    expect(page.get_by_test_id("create-scheduled-task-submit")).to_be_enabled()
    page.get_by_test_id("create-scheduled-task-submit").click()
    expect(page.get_by_test_id("create-scheduled-task-dialog")).to_be_hidden()
    updated = httpx.get(f"{automations_v2_server}/v1/scheduled-tasks/{task['id']}", timeout=10)
    updated.raise_for_status()
    assert (updated.json()["rrule"], updated.json()["session_mode"]) == (
        "FREQ=MINUTELY;INTERVAL=10",
        "continue",
    )
