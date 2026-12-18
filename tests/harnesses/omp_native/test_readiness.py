"""Readiness tests for the native omp harness executable resolution.

Mirrors the codex-native readiness pattern (``_find_codex_cli`` +
``HARNESS_NOT_CONFIGURED``): the omp launch resolver must honor
``OMNIGENT_OMP_PATH``, fall back to ``omp`` on ``PATH``, and raise an
actionable ``HARNESS_NOT_CONFIGURED`` error when no omp CLI exists — never
a generic launch failure.

The resolver's ``which`` seam is injected in every test so results stay
deterministic regardless of whether a real ``omp`` happens to be installed
on the test machine (the shared ``resolve_cli_binary`` ladder also probes
common global-install dirs).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.omp_native.main import (
    _find_omp_cli,
    resolve_omp_executable,
)


def test_find_omp_cli_honors_omp_path_override() -> None:
    """``OMNIGENT_OMP_PATH`` pointing at an executable wins over PATH."""
    env = {"OMNIGENT_OMP_PATH": "/custom/bin/omp"}
    seen: list[str] = []

    def fake_which(name: str) -> str | None:
        seen.append(name)
        return f"/resolved/{Path(name).name}" if name == "/custom/bin/omp" else None

    assert _find_omp_cli(env=env, which=fake_which) == "/resolved/omp"
    assert seen == ["/custom/bin/omp"]


def test_find_omp_cli_falls_back_to_path_omp() -> None:
    """Without the override, the resolver looks up plain ``omp`` on PATH."""
    env: dict[str, str] = {}
    seen: list[str] = []

    def fake_which(name: str) -> str | None:
        seen.append(name)
        return "/opt/omp/bin/omp" if name == "omp" else None

    assert _find_omp_cli(env=env, which=fake_which) == "/opt/omp/bin/omp"
    assert seen == ["omp"]


def test_find_omp_cli_returns_none_when_unresolvable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No override and no PATH entry resolves to ``None``.

    The shared resolver's global-install ladder always probes the real
    filesystem, so it is stubbed empty here to stay deterministic on
    machines that happen to have omp installed.
    """
    monkeypatch.setattr("omnigent._platform._cli_fallback_dirs", lambda: ())
    env: dict[str, str] = {}
    assert _find_omp_cli(env=env, which=lambda _name: None) is None


def test_resolve_omp_executable_raises_harness_not_configured_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing omp CLI raises ``HARNESS_NOT_CONFIGURED`` with the remedy hint.

    Mirrors the codex-native missing-CLI contract: the runner maps this code
    to an actionable 412 instead of a generic 500.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.omp_native.main._find_omp_cli", lambda **_kw: None
    )

    with pytest.raises(OmnigentError) as exc_info:
        resolve_omp_executable(which=lambda _name: None)

    assert exc_info.value.code == ErrorCode.HARNESS_NOT_CONFIGURED
    assert "OMNIGENT_OMP_PATH" in exc_info.value.message
    assert "omp" in exc_info.value.message.lower()


def test_resolve_omp_executable_returns_resolved_path() -> None:
    """When omp resolves, the executable path is returned unchanged."""
    resolved = resolve_omp_executable(
        env={"OMNIGENT_OMP_PATH": "/custom/omp"},
        which=lambda name: "/custom/omp" if name == "/custom/omp" else None,
    )
    assert resolved == "/custom/omp"


def test_omp_supports_auto_approve_detects_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe returns True when ``omp --help`` lists ``--auto-approve``."""
    import omnigent.harnesses.omp_native.main as omp_main

    class _Proc:
        returncode = 0
        stdout = "--auto-approve                    Auto-approve all tool calls\n"

    monkeypatch.setattr(omp_main.subprocess, "run", lambda *_a, **_k: _Proc())
    assert omp_main.omp_supports_auto_approve("/usr/bin/omp") is True


def test_omp_supports_auto_approve_fails_open_on_probe_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe error (missing binary, timeout) returns False, never raises.

    omp errors hard on unknown flags, so a false True is a hard spawn error;
    the probe must fail open so an older omp keeps working without the flag.
    """
    import omnigent.harnesses.omp_native.main as omp_main

    def _boom(*_a, **_k):
        raise OSError("no such executable")

    monkeypatch.setattr(omp_main.subprocess, "run", _boom)
    assert omp_main.omp_supports_auto_approve("/no/such/omp") is False


def test_omp_supports_auto_approve_requires_token_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prose mentions of 'auto-approve' do not trigger a false positive.

    The ``--plan-yolo`` help line says "auto-approve the plan" without the
    flag existing; a bare substring match would wrongly inject ``--auto-
    approve`` and hard-fail the spawn on an older omp.
    """
    import omnigent.harnesses.omp_native.main as omp_main

    class _Proc:
        returncode = 0
        stdout = "  --plan-yolo   ... auto-approve the plan on the model's first resolve call\n"

    monkeypatch.setattr(omp_main.subprocess, "run", lambda *_a, **_k: _Proc())
    assert omp_main.omp_supports_auto_approve("/usr/bin/omp") is False


def test_omp_skills_args_translates_the_filter() -> None:
    """``skills_filter`` maps onto omp's ``--no-skills`` / ``--skills`` knobs."""
    from omnigent.harnesses.omp_native.main import omp_skills_args

    # "all" (and unknown shapes) add no flags: omp auto-discovery runs.
    assert omp_skills_args("all") == []
    assert omp_skills_args(object()) == []
    # "none" suppresses discovery AND loading.
    assert omp_skills_args("none") == ["--no-skills"]
    # A name list becomes a comma-separated allowlist; non-strings are dropped.
    assert omp_skills_args(["git", "docker"]) == ["--skills=git,docker"]
    assert omp_skills_args(["git", 5, None]) == ["--skills=git"]
    # An empty name list adds no flag (omp defaults: auto-discovery on).
    assert omp_skills_args([]) == []