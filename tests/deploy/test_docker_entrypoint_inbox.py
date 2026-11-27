"""The Docker entrypoint turns the Inbox on, as `omnigent server` does."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_build_app_gives_the_app_an_inbox_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sys.path.insert(0, str(_REPO_ROOT))
    try:
        entrypoint = importlib.import_module("deploy.docker.entrypoint")
    finally:
        sys.path.remove(str(_REPO_ROOT))
    seen: dict[str, object] = {}

    def create_app(**kwargs: object) -> object:
        seen.update(kwargs)
        raise SystemExit

    monkeypatch.setattr("omnigent.server.app.create_app", create_app)
    database_url = f"sqlite:///{tmp_path}/t.db"
    entrypoint.run_migrations(database_url)
    resolved = entrypoint._ResolvedConfig(
        **{
            **dict.fromkeys(entrypoint._ResolvedConfig.__dataclass_fields__),
            "cfg": {},
            "database_url": database_url,
            "artifact_dir": tmp_path / "artifacts",
        }
    )
    with pytest.raises(SystemExit):
        entrypoint.build_app(resolved)
    assert isinstance(seen.get("inbox_item_store"), SqlAlchemyInboxItemStore)
