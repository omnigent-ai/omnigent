"""The workflow answers migration upgrades, downgrades and re-upgrades cleanly."""

from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory

from omnigent.db.utils import _build_alembic_config, get_or_create_engine

_REVISION = "4c1d7a9e2b6f"
_PREVIOUS = "9c27d4e8b6a1"


def test_workflow_answers_migration_round_trips(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'workflow-answers.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)

    assert ScriptDirectory.from_config(config).get_heads() == [_REVISION]

    command.upgrade(config, "head")
    assert "workflow_answers" in sa.inspect(engine).get_table_names()

    command.downgrade(config, _PREVIOUS)
    assert "workflow_answers" not in sa.inspect(engine).get_table_names()

    command.upgrade(config, "head")
    assert "workflow_answers" in sa.inspect(engine).get_table_names()
