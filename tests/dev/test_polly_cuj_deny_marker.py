"""The Polly CUJ guardrail check accepts both the named and legacy denial text."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_PATH = Path(__file__).resolve().parents[2] / ".claude/skills/polly-e2e-dev/polly_cuj.py"
_spec = importlib.util.spec_from_file_location("polly_cuj_under_test", _PATH)
assert _spec is not None and _spec.loader is not None
polly_cuj = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = polly_cuj
_spec.loader.exec_module(polly_cuj)

_REASON = "purpose is required"


def test_named_denial_matches() -> None:
    out = f'{{"error": "Denied by policy \'gate\': {_REASON}"}}'
    assert polly_cuj._is_policy_denial(out, _REASON)


def test_legacy_denial_matches() -> None:
    out = f'{{"error": "Denied by policy: {_REASON}"}}'
    assert polly_cuj._is_policy_denial(out, _REASON)


def test_reason_without_denial_does_not_match() -> None:
    assert not polly_cuj._is_policy_denial(f"note: {_REASON}", _REASON)


def test_bracketed_sdk_denial_matches() -> None:
    legacy = f'[Denied by policy: gate] {{"denied_by_policy": "gate", "reason": "{_REASON}"}}'
    named = f"[Denied by policy 'gate': {_REASON}]"
    assert polly_cuj._is_policy_denial(legacy, _REASON)
    assert polly_cuj._is_policy_denial(named, _REASON)
