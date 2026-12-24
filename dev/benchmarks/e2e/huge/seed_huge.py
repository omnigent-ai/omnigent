"""Seed huge-account / huge-session corpora for the scaling benchmark.

Account scale reuses ``dev/benchmarks/omnigent/seed.py`` (N sessions x 20
short items, 20 projects, half filed). Session scale adds "big" sessions with
realistic mixed items (``items.py``) through the production store API, so
``search_text``, FTS rows, positions and ``next_position`` are exactly what the
server writes. Big-session ids are written to ``<db file>.huge.json``.

    uv run --no-sync python -m dev.benchmarks.e2e.huge.seed_huge \
        --database-uri sqlite:////tmp/huge/acct2000.db --sessions 2000 \
        --big small:50,small:2000,small:20000,large:50,large:2000
"""

from __future__ import annotations

import argparse
import json
import random
import time
from pathlib import Path

from sqlalchemy.engine.url import make_url

from dev.benchmarks.e2e.huge.items import iter_turn_items
from dev.benchmarks.omnigent import seed as base_seed
from omnigent.db.utils import generate_agent_id
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

AGENT_NAME = "bench-agent"
_APPEND_BATCH = 200


def sidecar_path(db_uri: str) -> Path:
    """Path of the JSON file recording big-session ids for a SQLite DB URI."""
    database = make_url(db_uri).database or "huge"
    return Path(database + ".huge.json") if "/" in database else Path(f"/tmp/{database}.huge.json")


def append_items(
    conv: SqlAlchemyConversationStore, session_id: str, count: int, profile: str, rng_seed: int
) -> int:
    """Append ~``count`` realistic items to ``session_id`` in batches; return the count."""
    rng = random.Random(rng_seed)
    batch = []
    total = 0
    for item in iter_turn_items(rng, count, profile=profile, agent=AGENT_NAME):
        batch.append(item)
        if len(batch) >= _APPEND_BATCH:
            conv.append(session_id, batch)
            total += len(batch)
            batch = []
    if batch:
        conv.append(session_id, batch)
        total += len(batch)
    return total


def add_big_sessions(db_uri: str, specs: list[tuple[str, int]]) -> dict[str, dict[str, object]]:
    """Create one listable session per ``(profile, count)`` spec."""
    conv = SqlAlchemyConversationStore(db_uri)
    perms = SqlAlchemyPermissionStore(db_uri)
    perms.ensure_user(RESERVED_USER_LOCAL)
    out: dict[str, dict[str, object]] = {}
    for index, (profile, count) in enumerate(specs):
        started = time.monotonic()
        created = conv.create_session_with_agent(
            agent_id=generate_agent_id(),
            agent_name=AGENT_NAME,
            agent_bundle_location="bench/seed",
            agent_description=None,
            title=f"huge {profile} session with {count} items",
        )
        sid = created.conversation.id
        perms.grant(RESERVED_USER_LOCAL, sid, LEVEL_OWNER)
        n = append_items(conv, sid, count, profile, rng_seed=1000 + index)
        out[f"{profile}:{count}"] = {"id": sid, "items": n}
        print(f"seed_huge: {profile}:{count} -> {sid} ({n} items, {time.monotonic() - started:.1f}s)")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-uri", required=True)
    parser.add_argument("--sessions", type=int, required=True)
    parser.add_argument("--items-per-session", type=int, default=20)
    parser.add_argument("--big", default="", help="comma list of profile:count")
    args = parser.parse_args()
    started = time.monotonic()
    base_seed.seed(
        args.database_uri,
        sessions=args.sessions,
        items_per_session=args.items_per_session,
        projects=20,
        filed_fraction=0.5,
    )
    print(f"seed_huge: base corpus in {time.monotonic() - started:.1f}s")
    specs = []
    for token in filter(None, args.big.split(",")):
        profile, count = token.split(":")
        specs.append((profile, int(count)))
    if specs:
        sidecar = sidecar_path(args.database_uri)
        existing = json.loads(sidecar.read_text()) if sidecar.exists() else {}
        missing = [s for s in specs if f"{s[0]}:{s[1]}" not in existing]
        existing.update(add_big_sessions(args.database_uri, missing))
        sidecar.write_text(json.dumps(existing, indent=2))
        print(f"seed_huge: sidecar {sidecar}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
