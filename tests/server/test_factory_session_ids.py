"""The Factory runtime opens its stores with the session-id codec a deployment sets."""

from __future__ import annotations

from pathlib import Path

from tests.factory.test_session_ids import DECIMAL, _project, _round_trips


def test_the_runtime_opens_its_stores_with_the_codec_set_after_create_app(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    from tests.server.test_factory_access import _app

    app, _provider = _app(db_uri, tmp_path, "factory")
    app.state.factory_session_ids = DECIMAL
    try:
        factory = app.state.factory
        _round_trips(factory.tickets, factory.settings, factory.identities, _project(db_uri))
    finally:
        app.state.factory.close()
