"""A slow payload codec must not monopolize the server's conversation read pool."""

from __future__ import annotations

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until

_BOOTSTRAP = """
import base64
import json
import os
import time
from pathlib import Path

from omnigent.db import utils
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_init_store = SqlAlchemyConversationStore.__init__
_read_engines = {}


def _single_connection_store(self, *args, **kwargs):
    _init_store(self, *args, **kwargs)
    uri = self.conversation_storage_location or self.storage_location
    if uri not in _read_engines:
        _read_engines[uri] = utils.create_small_pool_engine(uri, pool_size=1, pool_timeout=0.5)
    self._conv_engine = _read_engines[uri]
    self._conv_session = utils.make_named_managed_session_maker(
        self._conv_engine, query_name_prefix="omnigent.conversation_store"
    )


SqlAlchemyConversationStore.__init__ = _single_connection_store
_gate = Path(os.environ["E2E_CODEC_GATE"])


def _encode(self, data_json):
    return base64.b64encode(data_json.encode()).decode("ascii")


def _decode(self, stored):
    decoded = [base64.b64decode(value).decode() for value in stored]
    if (
        _gate.with_suffix(".armed").exists()
        and not _gate.with_suffix(".release").exists()
        and any("blocked codec payload" in value for value in decoded)
    ):
        pool = self._conv_engine.pool
        ready = _gate.with_suffix(".ready.tmp")
        ready.write_text(
            json.dumps({"checked_out": pool.checkedout(), "pool_size": pool.size()})
        )
        ready.replace(_gate.with_suffix(".ready"))
        deadline = time.monotonic() + 30
        while not _gate.with_suffix(".release").exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("test did not release the payload codec")
            time.sleep(0.01)
    return decoded


SqlAlchemyConversationStore._encode_item_data = _encode
SqlAlchemyConversationStore._decode_item_data_batch = _decode

from omnigent.cli import main

main()
"""


def test_a_slow_snapshot_codec_releases_the_read_connection(tmp_path: Path) -> None:
    gate = tmp_path / "codec"
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_BOOTSTRAP,
            env={"E2E_CODEC_GATE": str(gate), "OMNIGENT_SKIP_WEB_UI": "true"},
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=45) as client,
    ):
        session_ids = []
        for text in ("blocked codec payload", "unrelated session"):
            imported = client.post(
                "/v1/imports",
                json={
                    "source": "claude",
                    "external_session_id": uuid.uuid4().hex,
                    "items": [
                        {
                            "type": "message",
                            "response_id": "turn-0",
                            "data": {
                                "role": "user",
                                "content": [{"type": "input_text", "text": text}],
                            },
                        },
                        {
                            "type": "message",
                            "response_id": "turn-0",
                            "data": {
                                "role": "assistant",
                                "agent": "claude-native-ui",
                                "content": [{"type": "output_text", "text": "saved reply"}],
                            },
                        },
                    ],
                },
            )
            assert imported.status_code == 201, imported.text
            assert imported.json()["item_count"] == 2
            session_ids.append(imported.json()["session_id"])
        slow_id, other_id = session_ids
        snapshot_path = f"/v1/sessions/{slow_id}?include_liveness=false&include_usage=false"
        before = client.get(snapshot_path)
        assert before.status_code == 200, before.text
        expected_items = before.json()["items"]
        assert len(expected_items) == 2
        before_page = client.get(f"/v1/sessions/{slow_id}/items")
        assert before_page.status_code == 200, before_page.text
        expected_api_items = before_page.json()["data"]
        assert len(expected_api_items) == 2

        gate.with_suffix(".armed").touch()
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(client.get, snapshot_path)
            try:
                poll_until(gate.with_suffix(".ready").exists, timeout_s=20, interval_s=0.02)
                pool_state = json.loads(gate.with_suffix(".ready").read_text())
                started = time.monotonic()
                other = client.get(
                    f"/v1/sessions/{other_id}",
                    params={
                        "include_items": "false",
                        "include_liveness": "false",
                        "include_usage": "false",
                    },
                )
                other_seconds = time.monotonic() - started
                still_decoding = not pending.done()
            finally:
                gate.with_suffix(".release").touch()
            snapshot = pending.result(timeout=20)

        print(
            "EVIDENCE "
            + json.dumps(
                {
                    **pool_state,
                    "unrelated_status": other.status_code,
                    "unrelated_seconds": round(other_seconds, 4),
                    "codec_still_blocked": still_decoding,
                    "snapshot_status": snapshot.status_code,
                    "snapshot_items": len(snapshot.json().get("items", [])),
                }
            ),
            flush=True,
        )
        assert pool_state == {"checked_out": 0, "pool_size": 1}
        assert other.status_code == 200, other.text
        assert still_decoding
        assert snapshot.status_code == 200, snapshot.text
        assert snapshot.json()["items"] == expected_items

        first = client.get(f"/v1/sessions/{slow_id}/items", params={"limit": 1})
        assert first.status_code == 200, first.text
        assert first.json() == {
            "object": "list",
            "data": expected_api_items[:1],
            "first_id": expected_api_items[0]["id"],
            "last_id": expected_api_items[0]["id"],
            "has_more": True,
        }
        last = client.get(
            f"/v1/sessions/{slow_id}/items",
            params={"limit": 1, "after": first.json()["last_id"]},
        )
        assert last.status_code == 200, last.text
        assert last.json() == {
            "object": "list",
            "data": expected_api_items[1:],
            "first_id": expected_api_items[1]["id"],
            "last_id": expected_api_items[1]["id"],
            "has_more": False,
        }
        stale = client.get(f"/v1/sessions/{slow_id}/items", params={"after": "ff" * 16})
        assert stale.status_code == 400, stale.text
        assert stale.json()["error"]["code"] == "stale_cursor"
