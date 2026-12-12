"""Subagent model settings follow the managed Pi providers."""

import json
from pathlib import Path

from omnigent.inner.pi_subagent_models import retarget_subagent_models

_URL = "https://workspace.example.com/ai-gateway/anthropic"


def _write_models(root: Path, provider_id: str, model_ids: list[str]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    provider = {"baseUrl": _URL, "models": [{"id": model_id} for model_id in model_ids]}
    (root / "models.json").write_text(json.dumps({"providers": {provider_id: provider}}))


def test_subagent_models_move_to_same_host_managed_provider(tmp_path: Path) -> None:
    user_dir, managed_dir = tmp_path / "user", tmp_path / "managed"
    _write_models(user_dir, "user-claude", ["model-a"])
    _write_models(managed_dir, "managed-claude", ["model-a"])
    settings = {
        "subagents": {
            "defaultModel": "user-claude/model-a",
            "agentOverrides": {"worker": {"model": "user-claude/model-a:low"}},
            "modelScope": {"allow": ["user-claude/*"]},
        }
    }

    result = retarget_subagent_models(settings, user_dir, managed_dir)

    subagents = result["subagents"]
    assert subagents["defaultModel"] == "managed-claude/model-a"
    assert subagents["agentOverrides"]["worker"]["model"] == "managed-claude/model-a:low"
    assert subagents["modelScope"]["allow"] == ["user-claude/*", "managed-claude/*"]


def test_subagent_models_unchanged_without_same_host_provider(tmp_path: Path) -> None:
    user_dir, managed_dir = tmp_path / "user", tmp_path / "managed"
    _write_models(user_dir, "user-claude", ["model-a"])
    managed_dir.mkdir()
    settings = {"subagents": {"defaultModel": "user-claude/model-a"}}

    assert retarget_subagent_models(settings, user_dir, managed_dir) == settings
