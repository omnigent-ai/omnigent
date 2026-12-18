"""The web transient-retry rule's scope, baseline and wiring.

The TypeScript analysis itself is covered by ``dev/lint/web_transient_retry.test.mjs``.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

from dev.lint import custom_lint
from dev.lint import lint_web_transient_retry as lint


def test_scans_maintained_web_sources_only() -> None:
    assert lint.is_scannable_path("web/src/lib/sessionsApi.ts")
    assert lint.is_scannable_path("web/src/pages/ApprovePage.tsx")
    for name in (
        "web/src/lib/sessionsApi.test.ts",
        "web/src/components/Thing.stories.tsx",
        "web/src/test/fixtures.ts",
        "web/src/projectHome/projectFileViewerTestUtils.tsx",
        "web/src/store/chatStore.testHarness.ts",
        "web/src/types/global.d.ts",
        "web/electron/main.ts",
        "dev/lint/web_transient_retry.mjs",
    ):
        assert not lint.is_scannable_path(name), name


def test_baseline_rejects_new_cases_and_asks_to_lower_fixed_ones() -> None:
    found = {
        "web/src/new.ts": [(3, "write")],
        "web/src/kept.ts": [(5, "query"), (9, "query")],
        "web/src/fixed.ts": [(2, "write")],
    }
    baseline = {"web/src/kept.ts": 2, "web/src/fixed.ts": 3}
    violations = lint.compare_with_baseline(found, baseline)
    assert violations == [
        "web/src/new.ts:3: write",
        "web/src/fixed.ts: 1 web-transient-retry case(s) left but 3 grandfathered; "
        "lower its count in web_transient_retry_baseline.json",
    ]


def test_a_file_over_its_count_lists_every_case_with_the_grandfathered_note() -> None:
    found = {"web/src/kept.ts": [(5, "query"), (9, "write")]}
    violations = lint.compare_with_baseline(found, {"web/src/kept.ts": 1})
    assert violations == [
        "web/src/kept.ts:5: query (1 grandfathered in this file)",
        "web/src/kept.ts:9: write (1 grandfathered in this file)",
    ]


def _scan_with(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, run) -> list[str]:
    """Run the real wrapper on one scannable file, with ``subprocess.run`` replaced by ``run``."""
    source = tmp_path / "web/src/feature/example.ts"
    source.parent.mkdir(parents=True)
    source.write_text('import { authenticatedFetch } from "@/lib/identity";\n')
    monkeypatch.setattr(lint.subprocess, "run", run)
    return lint._check_typescript([str(source)])


def _missing_node(*args, **kwargs):
    raise FileNotFoundError("node")


@pytest.mark.parametrize(
    ("run", "reason"),
    [
        (_missing_node, "cannot run web-transient-retry: node; install Node"),
        (
            lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "Cannot find 'typescript'"),
            "web-transient-retry failed: Cannot find 'typescript'; run pnpm install",
        ),
        (
            lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "not json", ""),
            "invalid web-transient-retry output",
        ),
    ],
    ids=["missing-node", "failed-process", "malformed-output"],
)
def test_a_failed_analysis_is_reported_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, run, reason: str
) -> None:
    # Compared with the baseline, no findings would ask to lower every grandfathered count.
    [message] = _scan_with(monkeypatch, tmp_path, run)
    assert message.startswith("web_transient_retry.mjs:1: " + reason)


def test_an_unreadable_source_is_reported_alone(tmp_path: Path) -> None:
    source = tmp_path / "web/src/feature/example.ts"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"\xff\xfe not utf-8")
    [message] = lint._check_typescript([str(source)])
    assert message.startswith(f"web_transient_retry.mjs:1: cannot read {source}")


def test_rule_is_registered_and_its_tests_run_in_the_precommit_hook() -> None:
    assert any(rule.name == lint.RULE_NAME for rule in custom_lint.RULES)
    config = yaml.safe_load(Path(".pre-commit-config.yaml").read_text())
    hook = next(
        hook for repo in config["repos"] for hook in repo["hooks"] if hook["id"] == "custom-lint"
    )
    assert "dev/lint/web_transient_retry.test.mjs" in hook["entry"]
    # The hook runs when only the baseline changes, so lowering a count is checked.
    assert re.search(hook["files"], lint.BASELINE.relative_to(Path.cwd()).as_posix())
