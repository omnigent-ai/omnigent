"""Validation of journal entries before they are stored."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from omnigent.entities import session_journal
from omnigent.entities.session_journal import (
    NOTE_BODY_MAX_BYTES,
    PLAN_DESCRIPTION_MAX_CHARS,
    PLAN_MAX_RAW_BYTES,
    PLAN_MAX_STEPS,
    PLAN_MAX_STEPS_CEILING,
    PLAN_MAX_STEPS_ENV,
    PLAN_NAME_MAX_CHARS,
    InvalidJournalEntryError,
    JournalEntryTooLargeError,
    normalize_content,
    normalize_note,
    normalize_plan,
    normalize_status,
    normalize_step_id,
    plan_max_steps,
)


@pytest.fixture(autouse=True)
def _default_step_limit(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run each test with the server's step limit unset, whatever the shell exports."""
    monkeypatch.delenv(PLAN_MAX_STEPS_ENV, raising=False)
    session_journal._parse_plan_max_steps.cache_clear()
    yield
    session_journal._parse_plan_max_steps.cache_clear()


def _step(step_id: str, *depends_on: str, **fields: object) -> dict[str, object]:
    return {"id": step_id, "name": step_id.title(), "depends_on": list(depends_on), **fields}


@pytest.mark.parametrize("step", ["propose", "opt-n1", "a", "x_2", "9lives", "a" * 64])
def test_step_ids_accept_short_lowercase_ids(step: str) -> None:
    assert normalize_step_id(f" {step} ") == step


@pytest.mark.parametrize("step", ["", "Propose", "-lead", "has space", "a" * 65, "ünï"])
def test_step_ids_reject_other_forms(step: str) -> None:
    with pytest.raises(InvalidJournalEntryError, match="step must be a short ID"):
        normalize_step_id(step)
    with pytest.raises(InvalidJournalEntryError, match="step must be a string"):
        normalize_step_id(7)


def test_status_text_is_required_except_for_started() -> None:
    assert normalize_status("started") == {"status": "started", "text": None}
    assert normalize_status("started", text="  ") == {"status": "started", "text": None}
    assert normalize_status("done", text="PR  #13102\nmerged") == {
        "status": "done",
        "text": "PR #13102 merged",
    }
    assert normalize_status("needs_input", text="Approve the deploy to prod?") == {
        "status": "needs_input",
        "text": "Approve the deploy to prod?",
    }
    for status in ("done", "needs_input", "failed"):
        with pytest.raises(InvalidJournalEntryError, match=f"text is required for a {status}"):
            normalize_status(status)


def test_status_rejects_unknown_values_and_extra_fields() -> None:
    # A step the agent can't get past waits for the user, so there's no "blocked".
    for status in ("running", "blocked"):
        with pytest.raises(InvalidJournalEntryError, match="status must be one of"):
            normalize_status(status, text="x")
    with pytest.raises(InvalidJournalEntryError, match="unknown status fields: emoji"):
        normalize_content("status", {"status": "done", "text": "ok", "emoji": "✅"})


def test_status_text_has_no_length_limit_and_stays_on_one_line() -> None:
    text = "Ran the suite ten times:\n  every run passed. " * 20
    assert normalize_status("done", text=text)["text"] == " ".join(text.split())


def test_note_is_trimmed_and_capped_in_bytes() -> None:
    assert normalize_note("\n# Summary\nbody\n\n") == {"body": "# Summary\nbody"}
    assert normalize_note("é" * (NOTE_BODY_MAX_BYTES // 2))["body"]
    with pytest.raises(JournalEntryTooLargeError, match="over the 4096-byte limit"):
        normalize_note("é" * (NOTE_BODY_MAX_BYTES // 2 + 1))
    with pytest.raises(InvalidJournalEntryError, match="must not be empty"):
        normalize_note(" \n ")


def test_plan_keeps_its_name_and_graph_and_defaults_dependencies() -> None:
    content = normalize_plan(
        [_step("baseline"), {"id": "profile", "name": "Profile", "depends_on": ["baseline"]}],
        name="  Cut GET /orders\n p95 by 20%  ",
    )
    assert content == {
        "name": "Cut GET /orders p95 by 20%",
        "source": "agent",
        "steps": [
            {"id": "baseline", "name": "Baseline", "goal": None, "depends_on": []},
            {"id": "profile", "name": "Profile", "goal": None, "depends_on": ["baseline"]},
        ],
    }
    only = normalize_plan([{"id": "only", "name": "Only"}], name="Only")
    assert only["steps"][0]["depends_on"] == []


def test_a_step_has_no_length_limit_on_its_name_or_goal_and_its_goal_keeps_its_lines() -> None:
    name = "Profile the endpoint under load " * 5
    goal = "p95 stays under 200 ms with:\n- 500 requests a second\n- a cold cache\n" * 20
    [step] = normalize_plan([_step("profile", name=name, goal=f"\n  {goal}  ")], name="Plan")[
        "steps"
    ]
    assert step["name"] == name.strip()
    assert step["goal"] == goal.strip()


@pytest.mark.parametrize(
    ("name", "message"),
    [
        (None, "a plan needs a name"),
        (" \n ", "name must not be empty"),
        (
            "n" * (PLAN_NAME_MAX_CHARS + 1),
            f"name must be at most {PLAN_NAME_MAX_CHARS} characters",
        ),
    ],
)
def test_plan_needs_a_one_line_name(name: object, message: str) -> None:
    with pytest.raises(InvalidJournalEntryError, match=message):
        normalize_plan([_step("a")], name=name)
    with pytest.raises(InvalidJournalEntryError, match=message):
        normalize_content(
            "plan", {"steps": [_step("a")], **({} if name is None else {"name": name})}
        )


@pytest.mark.parametrize(
    ("steps", "message"),
    [
        ([], "at least one step"),
        ([_step("a"), _step("a")], "step IDs must be unique: a"),
        ([_step("a", "missing")], "depends on steps not in the plan: missing"),
        ([_step("a", "b"), _step("b", "a"), _step("c")], "form a cycle among: a, b"),
        ([_step("a", "a")], "form a cycle among: a"),
        ([_step("a"), _step("b", "a", "a")], "lists a dependency twice"),
        ([_step("a", execution={"agent_id": "x"})], "unknown fields: execution"),
        ([{"id": "a", "name": "  "}], r"steps\[0\].name must not be empty"),
        (
            [_step(f"s{index}") for index in range(PLAN_MAX_STEPS + 1)],
            "at most 100 steps; the server's OMNIGENT_WORKFLOW_MAX_STEPS setting raises",
        ),
        ("a", "steps must be a list"),
    ],
)
def test_plan_rejects_invalid_graphs(steps: object, message: str) -> None:
    with pytest.raises(InvalidJournalEntryError, match=message):
        normalize_plan(steps, name="The plan")


def _steps(count: int) -> list[dict[str, object]]:
    return [_step(f"s{index}") for index in range(count)]


@pytest.mark.parametrize("limit", [5, 150, PLAN_MAX_STEPS_CEILING])
def test_the_server_setting_sets_the_step_limit(
    monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    monkeypatch.setenv(PLAN_MAX_STEPS_ENV, f" {limit} ")
    assert plan_max_steps() == limit
    content = normalize_content("plan", {"name": "Big", "steps": _steps(limit)})
    assert len(content["steps"]) == limit
    with pytest.raises(
        InvalidJournalEntryError, match=f"^a plan has at most {limit} steps"
    ) as exc:
        normalize_content("plan", {"name": "Big", "steps": _steps(limit + 1)})
    # At the ceiling, no setting raises the limit further.
    assert (PLAN_MAX_STEPS_ENV in str(exc.value)) == (limit < PLAN_MAX_STEPS_CEILING)


@pytest.mark.parametrize("raw", ["", "abc", "0", "-3", "1.5", str(PLAN_MAX_STEPS_CEILING + 1)])
def test_an_unset_or_invalid_setting_keeps_the_default_limit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str
) -> None:
    monkeypatch.setenv(PLAN_MAX_STEPS_ENV, raw)
    with caplog.at_level(logging.WARNING, logger="omnigent.entities.session_journal"):
        assert plan_max_steps() == PLAN_MAX_STEPS
    assert bool(caplog.records) == bool(raw)
    with pytest.raises(InvalidJournalEntryError, match="at most 100 steps"):
        normalize_plan(_steps(PLAN_MAX_STEPS + 1), name="Big")
    assert len(normalize_plan(_steps(PLAN_MAX_STEPS), name="Big")["steps"]) == PLAN_MAX_STEPS


def test_an_invalid_setting_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(PLAN_MAX_STEPS_ENV, "many-steps")
    with caplog.at_level(logging.WARNING, logger="omnigent.entities.session_journal"):
        plan_max_steps()
        plan_max_steps()
    assert [record.getMessage() for record in caplog.records] == [
        "OMNIGENT_WORKFLOW_MAX_STEPS='many-steps' must be a whole number from 1 to 500; "
        "using the default of 100 steps"
    ]


def test_an_explicit_step_limit_overrides_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PLAN_MAX_STEPS_ENV, "3")
    steps = _steps(PLAN_MAX_STEPS + 1)
    assert len(normalize_plan(steps, name="Big", max_steps=PLAN_MAX_STEPS_CEILING)["steps"]) == 101
    with pytest.raises(InvalidJournalEntryError, match="at most 2 steps"):
        normalize_plan(_steps(3), name="Big", max_steps=2)


def test_a_plan_carries_a_trimmed_proposed_description_only_when_given() -> None:
    content = normalize_content(
        "plan",
        {
            "name": "Triage",
            "steps": [_step("a")],
            "description": "\n Fix flaky tests.\nGive: suite ",
        },
    )
    assert content["description"] == "Fix flaky tests.\nGive: suite"
    assert "description" not in normalize_plan([_step("a")], name="Triage")


@pytest.mark.parametrize(
    ("description", "message"),
    [
        (" \n ", "description must not be empty"),
        ("d" * (PLAN_DESCRIPTION_MAX_CHARS + 1), "description must be at most 2000 characters"),
        (7, "description must be a string"),
    ],
)
def test_a_plans_description_follows_the_workflow_description_rules(
    description: object, message: str
) -> None:
    with pytest.raises(InvalidJournalEntryError, match=message):
        normalize_plan([_step("a")], name="Triage", description=description)


def test_plan_raw_size_is_capped() -> None:
    steps = [_step(f"s{index}", goal="g" * 300, name="n" * 80) for index in range(PLAN_MAX_STEPS)]
    with pytest.raises(
        JournalEntryTooLargeError, match=f"over the {PLAN_MAX_RAW_BYTES}-byte limit"
    ):
        normalize_plan(steps, name="The plan")


def test_contents_only_for_kinds_with_a_writer() -> None:
    with pytest.raises(InvalidJournalEntryError, match="unknown plan fields: version"):
        normalize_content("plan", {"name": "A", "steps": [_step("a")], "version": 7})
    with pytest.raises(InvalidJournalEntryError, match="dispatch entries can't be written yet"):
        normalize_content("dispatch", {})
    with pytest.raises(InvalidJournalEntryError, match="kind must be one of"):
        normalize_content("objective", {})
