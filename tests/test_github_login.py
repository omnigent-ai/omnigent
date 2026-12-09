"""The host's GitHub login rule matches the web's, case for case."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnigent.github_login import looks_like_github_login

_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "github_logins.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("login", _CASES["accepted"])
def test_the_shared_accepted_logins_look_like_logins(login: str) -> None:
    assert looks_like_github_login(login)


@pytest.mark.parametrize("login", _CASES["rejected"])
def test_the_shared_rejected_logins_do_not(login: str) -> None:
    assert not looks_like_github_login(login)
