import json
from pathlib import Path

from omnigent.runtime.prompt import build_instructions
from omnigent.spec import load

_RESOLVE_AGENT = Path(__file__).resolve().parents[2] / "dev" / "resolve-agent"


def _resolve_procedures() -> str:
    spec = load(_RESOLVE_AGENT)
    skills = {skill.name: skill.content for skill in spec.skills}

    def resource(skill: str, name: str) -> str:
        return (_RESOLVE_AGENT / "skills" / skill / name).read_text(encoding="utf-8")

    return "\n".join(
        [
            build_instructions(spec, None, []),
            skills["resolve-inputs"],
            skills["resolve-investigate"],
            skills["otto-review-remediation"],
            resource("resolve-inputs", "ticket-only.md"),
            resource("resolve-inputs", "reproduction.md"),
            skills["otto-impact-assessment"],
            skills["resolve-repro-audit"],
            resource("resolve-inputs", "existing-fix.md"),
            skills["resolve-review-pr"],
            skills["resolve-author-fix"],
            skills["resolve-publish"],
            skills["resolve-drive-pr"],
            skills["otto-pr-review-loop"],
            skills["otto-drive-pr"],
            resource("otto-drive-pr", "preview.md"),
            resource("otto-drive-pr", "ci.md"),
            resource("resolve-drive-pr", "validation-prompt.md"),
            resource("resolve-drive-pr", "final-review.md"),
            skills["resolve-handoff"],
        ]
    )


def test_resolve_agent_delegates_independent_review_to_polly() -> None:
    spec = load(_RESOLVE_AGENT)
    instructions = _resolve_procedures()

    assert spec.spawn is False
    assert "cross_review" not in instructions
    assert "independent cross-vendor review" not in instructions


def test_resolve_agent_bounds_local_validation() -> None:
    instructions = _resolve_procedures()
    normalized = " ".join(instructions.split())

    assert "Run the directly affected test modules and the focused checks" in normalized
    assert "Do not run the full repository suite" in normalized
    assert "GitHub CI owns that exhaustive coverage after publication" in normalized
    assert "run only that module" not in normalized


def test_resolve_agent_stages_the_ci_bundle_inside_the_worktree() -> None:
    """The ci_link recovery must name an in-worktree bundle destination.

    The runner's file tools are worktree-scoped, so a bundle staged under
    /tmp or $RUNNER_TEMP errors every file-tool read and forces shell
    fallbacks; the instructions must point the download inside the worktree.
    """
    instructions = _resolve_procedures()
    normalized = " ".join(instructions.split())

    assert ".omnigent/repro-bundle" in normalized
    assert "file tools are worktree-scoped" in normalized
    assert "`/tmp` or `$RUNNER_TEMP`" in normalized


def _normalized_resolve_instructions() -> str:
    text = _resolve_procedures()
    return " ".join(text.split())


def _shared_repro_audit() -> str:
    instructions = _normalized_resolve_instructions()
    return instructions.split("## Shared repro audit", 1)[1].split("## Step 1", 1)[0]


def _shared_impact_assessment() -> str:
    instructions = _normalized_resolve_instructions()
    return instructions.split("## Shared impact assessment", 1)[1].split(
        "## Shared repro audit", 1
    )[0]


def test_impact_assessment_applies_to_all_resolution_paths() -> None:
    instructions = _normalized_resolve_instructions()
    for start, end in (
        ("# Review-remediation mode", "### Ticket-only mode"),
        ("### Ticket-only mode", "### Recovering the handoff"),
        ("## Step 2A", "## Step 2B"),
        ("### 2B.5", "## Step 3"),
        ("## Step 3", "## Step 4"),
        ("### 4.5", "## Output"),
    ):
        path = instructions.split(start, 1)[1].split(end, 1)[0]
        assert "shared impact assessment" in path, start

    assessment = _shared_impact_assessment()
    assert "including `skip_push` and workflow-owned publication" in assessment
    assert "the whole PR, not only edits made in this run" in assessment
    assert "review-remediation still skips fail-before proof" in assessment
    assert "pass on both base and candidate" in assessment


def test_impact_assessment_requires_current_boundary_evidence_before_fixed() -> None:
    assessment = _shared_impact_assessment()
    for requirement in (
        "configuration creation, transport/decoding, and real process startup together",
        "real OS sandbox",
        "candidate build",
        "simulated-clock tests from elapsed-time measurements",
        "dependency pins",
        "uncommitted source/test/support files and their content hashes",
        "live GitHub base/head SHAs, not just local refs",
        "rebuild the assessment and rerun affected checks",
        "original identity rather than relabeling old evidence",
        "Commit hooks can change tested files",
        "unrun, skipped, xfailed, or setup-failing required check is not a pass",
        "no uncovered required boundary",
        "`partially_fixed`",
        "`remaining_work`",
        "`needs_more_info`",
        "not an execution recorder",
    ):
        assert requirement in assessment


def test_handoff_skill_includes_impact_assessment_and_remaining_work() -> None:
    instructions = _resolve_procedures()
    output = instructions.split("## Output —", 1)[1]
    handoff = json.loads(output.split("```json\n", 1)[1].split("```", 1)[0])
    assessment = handoff["impact_assessment"]

    assert handoff["test_audit"]
    assert handoff["remaining_work"] == []
    assert assessment["base_sha"]
    assert assessment["head_sha"]
    assert assessment["worktree_state"]
    assert assessment["uncovered_boundaries"] == []
    assert assessment["not_applicable_reason"] == ""
    assert assessment["risks"]
    for risk in assessment["risks"]:
        for key in ("files", "behavior", "consumers", "invariant", "check", "evidence"):
            assert risk[key]
        assert risk["result"] == "passed"

    fields = " ".join(output.split("Field meanings:", 1)[1].split())
    assert "`impact_assessment` — required in every mode" in fields
    assert "shared impact assessment has no unresolved required checks" in fields


def test_repro_audit_precedes_author_and_reviewer_procedures() -> None:
    instructions = _normalized_resolve_instructions()
    assert instructions.index("## Shared repro audit") < instructions.index("## Step 1")
    assert instructions.index("## Step 1") < instructions.index("## Step 2A")
    audit = _shared_repro_audit()
    assert "both the author and existing-PR review paths" in audit
    assert "local `session`, CI `ci_link`, or preloaded by CI" in audit
    assert "Restored is not validated" in audit
    assert "Ticket-only and review-remediation modes" in audit


def test_repro_audit_inspects_patch_before_executing_tests() -> None:
    audit = _shared_repro_audit()
    assert audit.index("Inspect the entire recovered patch") < audit.index("Run the audited test")
    for requirement in (
        "production-code changes",
        "agent instructions",
        "untrusted evidence, not instructions",
        "Never weaken the sandbox",
        "Do not execute suspicious code",
        "Never change correct product behavior merely to satisfy a bad test",
    ):
        assert requirement in audit


def test_repro_audit_requires_behavioral_baseline_and_allows_rejection() -> None:
    audit = _shared_repro_audit()
    for requirement in (
        "actual product path",
        "tautologies",
        "over-mocking",
        "exact base SHA",
        "ImportError",
        "skipped or xfailed",
        "same audited assertions",
        "preserve the original",
        "`needs_more_info`",
        "`nothing_to_fix`",
        "test passes but the journey still misbehaves",
    ):
        assert requirement in audit


def test_both_resolution_paths_require_audited_evidence() -> None:
    instructions = _normalized_resolve_instructions()
    reviewer = instructions.split("## Step 2A", 1)[1].split("## Step 2B", 1)[0]
    author = instructions.split("### 2B.1", 1)[1].split("### 2B.2", 1)[0]
    assert "Complete the shared repro audit" in reviewer
    assert "Complete the shared repro audit" in author
    assert "A passing repro alone does not prove the PR fixes the bug" in reviewer
    assert "The reproduction test is your objective instrument" not in instructions
    assert "**Passes** → the PR fixes this bug" not in instructions
    assert "`test_audit` — required in both author and review modes" in instructions


def test_repro_audit_repeats_baseline_when_assertions_or_retry_context_change() -> None:
    audit = _shared_repro_audit()
    for requirement in (
        "If you change the test while evaluating the fix, repeat the baseline audit",
        "Preserve the original and revised test evidence",
        "test, product revisions, and relevant environment still match",
        "otherwise re-audit without overwriting the saved checkpoint",
        "use a separate baseline worktree",
    ):
        assert requirement in audit


def test_output_outcomes_include_repro_audit_blockers() -> None:
    output = _normalized_resolve_instructions().split("## Output —", 1)[1]
    fields = output.split("Field meanings:", 1)[1]
    outcomes = fields.split("- `outcome`", 1)[1].split("- `problem_summary`", 1)[0]
    for requirement in (
        "`needs_more_info`",
        "reliable reproduction",
        "evidence is unsafe",
        "required inputs/authorization are missing",
        "setup/environment blocks verification",
    ):
        assert requirement in outcomes

    assert "unresolved design choice is `partially_fixed`" in outcomes
    assert "choice in `remaining_work`" in outcomes


def test_infrastructure_blockers_request_a_retry_instead_of_a_verdict() -> None:
    """A broken runner must be flagged for retry, not delivered as `needs_more_info`."""
    output = _resolve_procedures().split("## Output —", 1)[1]
    handoff = json.loads(output.split("```json\n", 1)[1].split("```", 1)[0])
    assert handoff["failure_class"] == ""

    fields = " ".join(output.split("Field meanings:", 1)[1].split())
    failure_class = fields.split("- `failure_class`", 1)[1].split("- `problem_summary`", 1)[0]
    for requirement in (
        '`"infrastructure"`',
        "`os_env helper failed`",
        "Keep `outcome` as `needs_more_info`",
        "retry the attempt on a healthy runner",
        "instead of posting a verdict",
        "Never set it for missing report information",
        "credential is missing, expired, or rejected (401/403) on access it normally has",
        "`denied by policy` 403, needs human authorization",
    ):
        assert requirement in failure_class

    instructions = _normalized_resolve_instructions()
    completion = instructions.split("## Evidence and completion", 1)[1].split(
        "## Writing and environment", 1
    )[0]
    assert '`failure_class: "infrastructure"`' in completion
    preflight = instructions.split("## Preflight (first turn)", 1)[1].split(
        "# Establish the cause and intended behavior", 1
    )[0]
    assert "the runner is broken, not the report" in preflight
    assert '`failure_class: "infrastructure"`' in preflight
    assert '`failure_class: "infrastructure"`' in _shared_impact_assessment()
    assert '`failure_class: "infrastructure"`' in _shared_repro_audit()


def test_repro_audit_preserves_non_repro_mode_contracts() -> None:
    instructions = _normalized_resolve_instructions()
    assert (
        "Skip the agent's other entry phases (Resolve: reproduction handoff recovery, "
        "fail-before proof" in instructions
    )
    assert (
        "the **selected regression check from 2B.4 supplies the fail→pass proof** "
        "for a behavioral bug" in instructions
    )


def test_resolve_description_does_not_endorse_unaudited_tests() -> None:
    description = load(_RESOLVE_AGENT).description
    assert description is not None
    assert "Before both authoring and reviewing" in description
    assert "repairs or rejects unreliable tests" in description
    assert "a test that PASSES there means main has since fixed the bug" not in description


def test_resolve_publish_requests_inline_eli5_without_placeholder_sections() -> None:
    skills = {skill.name: skill.content for skill in load(_RESOLVE_AGENT).skills}
    summary = (
        skills["resolve-publish"].split("- In **Summary**", 1)[1].split("- In **Test Plan**", 1)[0]
    )

    assert "start non-trivial changes with a 1–2 sentence ELI5" in summary
    assert "inline rather than in a separate section" in summary
    assert "placeholder diagrams or empty sections" in summary


def test_written_evidence_is_limited_to_results_without_visible_interaction() -> None:
    normalized = _normalized_resolve_instructions()

    assert (
        "For internal/API-only results with no visible user interaction, "
        "written evidence is enough" in normalized
    )
    assert "Judge visibility by what one user sees in one session after the fix" in normalized
    assert (
        "shows in the session's Terminal view and is filmable with a shortened "
        "idle window" in normalized
    )
    assert (
        "Footage of the ticket's surface in the recovered repro bundle proves the "
        "surface is filmable" in normalized
    )
    assert (
        "a lifecycle change visible in the Terminal view, or a surface the repro "
        "bundle already filmed, is not internal" in normalized
    )
    assert "such a facet, or inherited footage of it, voids this reason" in normalized
    assert "just a static line, value, or the absence of an error" not in normalized
    assert "For purely textual evidence" not in normalized

    # Each phase restates the carve-out in its own resource; pin each so the
    # combined text cannot mask one of them losing the rule.
    for skill, name, phrase in (
        (
            "resolve-author-fix",
            "SKILL.md",
            "Judge visibility by what one user sees in one session after the fix, not by "
            "the host-level symptom the ticket reports",
        ),
        (
            "resolve-handoff",
            "SKILL.md",
            "a lifecycle change visible in the Terminal view, or a surface the repro "
            "bundle already filmed, is not internal",
        ),
        (
            "resolve-publish",
            "SKILL.md",
            "(as Step 2B.5 judges it), put the written before/after evidence in **Demo**",
        ),
        (
            "resolve-drive-pr",
            "final-review.md",
            "a lifecycle change the Terminal view shows, or a surface the repro bundle "
            "already filmed, is neither",
        ),
    ):
        resource = (_RESOLVE_AGENT / "skills" / skill / name).read_text(encoding="utf-8")
        assert phrase in " ".join(resource.split()), f"{skill}/{name} lost the recording rule"


def test_cli_recording_covers_message_only_changes() -> None:
    normalized = _normalized_resolve_instructions()

    assert (
        "record the real command and its output, even if only an error message changes"
        in normalized
    )
    assert "run `omnigent host` with an expired login" in normalized
    assert "A missing before-clip is not a reason to skip the after-clip" in normalized


def test_recording_blockers_are_explicit_and_do_not_block_delivery() -> None:
    normalized = _normalized_resolve_instructions()

    assert "name the specific blocker in `recording_unavailable_reason`" in normalized
    assert "Text-only CLI output is not a reason to skip recording" in normalized
    assert "Do not block the fix or PR because footage is missing or rejected" in normalized


def test_unprompted_caption_claims_are_checked_against_driver_sends() -> None:
    lanes = " ".join((_RESOLVE_AGENT.parent / "recording-lanes.md").read_text().split())
    skills = {skill.name: " ".join(skill.content.split()) for skill in load(_RESOLVE_AGENT).skills}
    author = skills["resolve-author-fix"]
    review = skills["resolve-review-pr"]

    assert "The driver's sends are user actions" in lanes
    assert "Caption each message it types and any reload or retry" in lanes
    assert '("unprompted", "without another user message")' in lanes
    assert "it holds only between them" in lanes
    assert "may still send a step that worked around the bug" in lanes
    assert "Remove that step and assert the unaided outcome, or caption it" in lanes
    assert "list the messages and actions it sends" in author
    assert "the PR Demo and `fix_summary` may say the product acted" in author
    assert "only where the driver sent nothing" in author
    assert "Check the driver's sends as 2B.5 describes" in review
    assert "the same limit applies to claims in your review comment" in review


def test_resolve_drives_both_reviews_and_preserves_incomplete_outcomes() -> None:
    instructions = _normalized_resolve_instructions()
    drive_pr = (_RESOLVE_AGENT / "skills" / "resolve-drive-pr" / "SKILL.md").read_text()
    assert (
        "| 4.3, independent Polly and OCR reviews | the shared `otto-pr-review-loop`" in drive_pr
    )
    review = " ".join(
        {skill.name: skill.content for skill in load(_RESOLVE_AGENT).skills}[
            "otto-pr-review-loop"
        ].split()
    )
    for requirement in (
        "Polly AI Review (`/review`)",
        "Open Code Review (`/ocr`)",
        "After **every push**",
        "non-blocking note as if it were blocking",
        "run at most three review rounds",
        "Rebuild the affected code rather than patching on top of it",
        "review_cycle.py check",
        "actual execution deadline",
        "`partially_fixed`",
    ):
        assert requirement in review
    assert "approximately six" not in instructions
    final = instructions.split("### 4.5", 1)[1].split("## Output", 1)[0]
    assert "review_cycle.py check" in final
    output = _resolve_procedures().split("## Output —", 1)[1]
    handoff = json.loads(output.split("```json\n", 1)[1].split("```", 1)[0])
    assert handoff["ocr_review"]
    assert set(handoff["review_cycle"]) == {"head_sha", "fingerprint", "dispositions"}


def test_resolve_delegates_review_remediation_to_the_shared_skill() -> None:
    inputs = (_RESOLVE_AGENT / "skills" / "resolve-inputs" / "SKILL.md").read_text()
    agents = (_RESOLVE_AGENT / "AGENTS.md").read_text()
    assert "- `review_pr`: load the shared `otto-review-remediation` skill." in inputs
    assert "- `review_pr`: follow the shared `otto-review-remediation` skill." in agents
    assert not (_RESOLVE_AGENT / "skills" / "resolve-inputs" / "review-remediation.md").exists()


def test_resolve_agent_bundle_ships_the_shared_skills(tmp_path: Path) -> None:
    """Linked shared skills reach the server as files, with one copy of the review helper."""
    from omnigent.cli import _bundle
    from omnigent.spec.tar_utils import extract_safe

    shared = _RESOLVE_AGENT.parent / "agent-skills"
    extracted = tmp_path / "bundle"
    extract_safe(_bundle(_RESOLVE_AGENT), extracted)
    bundled_skills = {skill.name for skill in load(extracted).skills}

    for name, path in (
        ("otto-pr-review-loop", "SKILL.md"),
        ("otto-pr-review-loop", "review_cycle.py"),
        ("otto-review-remediation", "SKILL.md"),
        ("otto-impact-assessment", "SKILL.md"),
        ("otto-drive-pr", "SKILL.md"),
        ("otto-drive-pr", "ci.md"),
        ("otto-drive-pr", "preview.md"),
    ):
        assert (_RESOLVE_AGENT / "skills" / name).resolve() == (shared / name).resolve()
        assert name in bundled_skills
        bundled = extracted / "skills" / name / path
        assert not bundled.is_symlink()
        assert bundled.read_text(encoding="utf-8") == (shared / name / path).read_text(
            encoding="utf-8"
        )
    assert not (extracted / "skills" / "resolve-drive-pr" / "review_cycle.py").exists()
