"""Real uploads keep bundle hashing bounded and preserve content-addressed installs."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.live_server import isolated_local_server
from tests._helpers.session import bundle_files

_REPO = Path(__file__).resolve().parents[2]
_PROFILE_DIGEST_BOOTSTRAP = """
import json
import os
import time
import tracemalloc

from omnigent.server import bundles

_digest = bundles.bundle_content_digest


def profiled_digest(bundle):
    # Isolate the hash's scratch space from validation and spec extraction.
    tracemalloc.start()
    started = time.process_time()
    try:
        result = _digest(bundle)
        elapsed = time.process_time() - started
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    with open(os.environ["E2E_BUNDLE_DIGEST_METRICS"], "a") as output:
        output.write(json.dumps({
            "digest": result,
            "bundle_bytes": len(bundle),
            "cpu_s": elapsed,
            "peak_bytes": peak,
        }) + "\\n")
    return result


bundles.bundle_content_digest = profiled_digest

from omnigent.cli import main

main()
"""
_CONFIG = b"""spec_version: 1
name: bounded-bundle
prompt: Answer the user.
executor:
  type: omnigent
  config:
    harness: claude-sdk
"""


def test_bundle_installs_hash_large_assets_with_bounded_scratch(tmp_path: Path) -> None:
    metrics_path = tmp_path / "digest-metrics.jsonl"
    asset = b"a" * (4 * 1024 * 1024) + b"tail"
    original = bundle_files({"config.yaml": _CONFIG, "assets/data.bin": asset})
    reordered = bundle_files({"./assets/data.bin": asset, "./config.yaml": _CONFIG})
    changed = bundle_files(
        {"config.yaml": _CONFIG, "assets/data.bin": b"b" * (16 * 1024 * 1024) + b"new-tail"}
    )
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_PROFILE_DIGEST_BOOTSTRAP,
            env={
                "E2E_BUNDLE_DIGEST_METRICS": str(metrics_path),
                "OMNIGENT_SKIP_WEB_UI": "true",
                "OPENAI_API_KEY": None,
                "PYTHONTRACEMALLOC": None,
            },
            cwd=_REPO,
        ) as base_url,
        httpx.Client(
            base_url=base_url,
            headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
            trust_env=False,
            timeout=60,
        ) as client,
    ):
        installed = []
        for bundle in (original, reordered, changed):
            response = client.post(
                "/v1/agents", files={"bundle": ("agent.tar.gz", bundle, "application/gzip")}
            )
            assert response.status_code == 200, response.text
            installed.append(response.json())
        first, same, updated = installed
        assert first["name"] == same["name"] == updated["name"] == "bounded-bundle"
        assert first["id"] == same["id"] == updated["id"]
        assert same["version"] == first["version"]
        assert updated["version"] == first["version"] + 1
        listed = client.get("/v1/agents", params={"scope": "user"})
        assert listed.status_code == 200, listed.text
        assert [(agent["id"], agent["version"]) for agent in listed.json()["data"]] == [
            (updated["id"], updated["version"])
        ]

    metrics = [json.loads(line) for line in metrics_path.read_text().splitlines()]
    print(json.dumps({"bundle_digest_metrics": metrics}))
    assert len(metrics) == 3, metrics
    assert metrics[0]["digest"] == metrics[1]["digest"] != metrics[2]["digest"]
    assert all(metric["peak_bytes"] < 4 * 1024 * 1024 for metric in metrics), metrics
