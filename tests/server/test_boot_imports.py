"""Server boot must not load SDKs that only some requests use."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

from tests._helpers.live_server import isolated_process_env

# A fresh interpreter, so modules other tests imported don't count.
_BUILD_APP = dedent("""\
    import sys
    from pathlib import Path

    from fastapi.testclient import TestClient

    from omnigent.runtime import init as init_runtime
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    root = Path(sys.argv[1])
    db_uri = f"sqlite:///{root / 'boot.db'}"
    stores = dict(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=LocalArtifactStore(str(root / "artifacts")),
    )
    stores["agent_cache"] = AgentCache(
        artifact_store=stores["artifact_store"], cache_dir=root / "cache"
    )
    init_runtime(**stores)
    app = create_app(**stores)
    # Run startup and serve a request, so a startup hook that loads the SDK also fails.
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    print("LOADED_MCP_MODULES", sorted(m for m in sys.modules if m.split(".")[0] == "mcp"))
    """)


def test_building_the_server_app_does_not_import_the_mcp_sdk(tmp_path: Path) -> None:
    """The MCP SDK loads on the first MCP pool or registry call, not at server startup."""
    result = subprocess.run(
        [sys.executable, "-c", _BUILD_APP, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[2],
        env=isolated_process_env(tmp_path, {}, {"PATH": os.defpath}),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "LOADED_MCP_MODULES []" in result.stdout, output
