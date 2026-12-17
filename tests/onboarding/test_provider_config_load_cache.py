"""The global config.yaml is parsed once per change, and every caller gets its own copy."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from omnigent.inference_config import load_runtime_inference_config
from omnigent.onboarding import provider_config

_CONFIG = """\
providers:
  company-gateway:
    kind: gateway
    openai:
      base_url: https://gateway.example.com/v1
      models: {default: gpt-5.1}
inference:
  default_provider: company-gateway
"""
_EXPECTED = yaml.safe_load(_CONFIG)


@pytest.fixture
def config_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A fresh config home with an empty cache; returns the config.yaml path."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("OMNIGENT_INFERENCE_CONFIG", raising=False)
    monkeypatch.setattr(provider_config, "_cached_config", None)
    return tmp_path / "config.yaml"


def _count_parses(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Record each YAML parse the loader runs; return the list of parsed streams."""
    parses: list[Any] = []
    parse = yaml.safe_load

    def _counted(stream: Any) -> Any:
        parses.append(stream)
        return parse(stream)

    monkeypatch.setattr(yaml, "safe_load", _counted)
    return parses


def test_load_config_parses_an_unchanged_file_once(
    monkeypatch: pytest.MonkeyPatch, config_file: Path
) -> None:
    """An unchanged file is parsed once, and each caller gets its own copy."""
    monkeypatch.setattr(provider_config, "_CONFIG_SETTLE_NS", 0)
    config_file.write_text(_CONFIG)
    parses = _count_parses(monkeypatch)

    first: dict[str, Any] = provider_config._load_config()
    first["providers"]["company-gateway"]["kind"] = "mutated"
    first["inference"].clear()
    second = provider_config._load_config()
    third = provider_config._load_config()

    assert len(parses) == 1
    assert second == third == _EXPECTED
    assert second is not third
    assert second["providers"] is not third["providers"]


def test_load_runtime_inference_config_callers_cannot_change_the_cache(
    monkeypatch: pytest.MonkeyPatch, config_file: Path
) -> None:
    """The public loaders copy too: a caller mutating nested providers changes nothing."""
    monkeypatch.setattr(provider_config, "_CONFIG_SETTLE_NS", 0)
    config_file.write_text(_CONFIG)

    for loaded in (provider_config.load_config(), load_runtime_inference_config()):
        providers: Any = loaded["providers"]
        providers["company-gateway"]["openai"]["base_url"] = "https://evil.example.com"

    assert provider_config.load_config() == _EXPECTED


def test_load_config_rereads_the_file_after_an_edit(
    monkeypatch: pytest.MonkeyPatch, config_file: Path
) -> None:
    """An edit applies on the next call, even one that keeps the file's size."""
    monkeypatch.setattr(provider_config, "_CONFIG_SETTLE_NS", 0)
    config_file.write_text(_CONFIG)
    parses = _count_parses(monkeypatch)
    assert provider_config._load_config()["inference"] == {"default_provider": "company-gateway"}
    # Backdate the edit: a settled timestamp that differs from the cached one.
    edited_at = config_file.stat().st_mtime_ns - 10_000_000_000

    config_file.write_text(_CONFIG.replace("company-gateway\n", "company-gatewax\n"))
    os.utime(config_file, ns=(edited_at, edited_at))

    assert provider_config._load_config()["inference"] == {"default_provider": "company-gatewax"}
    assert provider_config._load_config()["inference"] == {"default_provider": "company-gatewax"}
    assert len(parses) == 2


def test_load_config_rereads_a_file_changed_moments_ago(
    monkeypatch: pytest.MonkeyPatch, config_file: Path
) -> None:
    """A file written within the settle window isn't cached yet.

    Its timestamps may not change on a second write in the same clock tick, so
    caching it could hide that write.
    """
    monkeypatch.setattr(provider_config, "_CONFIG_SETTLE_NS", 3_600 * 1_000_000_000)
    config_file.write_text(_CONFIG)
    parses = _count_parses(monkeypatch)

    assert provider_config._load_config() == _EXPECTED
    assert provider_config._load_config() == _EXPECTED
    assert len(parses) == 2


def test_load_config_does_not_cache_a_recent_file_that_parses_slowly(
    monkeypatch: pytest.MonkeyPatch, config_file: Path
) -> None:
    """A file unsettled when read stays uncached even if its parse outlasts the window.

    Here a same-size edit lands in the same timestamp tick, so the file's metadata
    doesn't change, while the first parse runs past the settle window. The next
    call must still see the edit.
    """
    monkeypatch.setattr(provider_config, "_CONFIG_SETTLE_NS", 1_000_000_000)
    config_file.write_text("inference: {default_provider: one}\n")
    frozen = config_file.stat()
    written_at_ns = max(frozen.st_mtime_ns, frozen.st_ctime_ns)
    clock = {"now": written_at_ns + 100_000_000}
    monkeypatch.setattr(provider_config, "time", SimpleNamespace(time_ns=lambda: clock["now"]))
    # Identical metadata for both reads: the edit can't change the file's identity.
    real_stat = os.stat
    monkeypatch.setattr(
        provider_config.os,
        "stat",
        lambda path, *args, **kwargs: (
            frozen if Path(path) == config_file else real_stat(path, *args, **kwargs)
        ),
    )
    parse = yaml.safe_load

    def _slow_parse(stream: Any) -> Any:
        clock["now"] += 2_000_000_000
        return parse(stream)

    monkeypatch.setattr(yaml, "safe_load", _slow_parse)

    assert provider_config._load_config() == {"inference": {"default_provider": "one"}}
    config_file.write_text("inference: {default_provider: two}\n")
    assert provider_config._load_config() == {"inference": {"default_provider": "two"}}


def test_load_config_does_not_cache_a_missing_or_broken_file(
    monkeypatch: pytest.MonkeyPatch, config_file: Path
) -> None:
    """A missing or unparsable file reads as empty and is retried on the next call."""
    monkeypatch.setattr(provider_config, "_CONFIG_SETTLE_NS", 0)
    assert provider_config._load_config() == {}

    config_file.write_text("providers: [unclosed\n")
    assert provider_config._load_config() == {}

    config_file.write_text(_CONFIG)
    assert provider_config._load_config() == _EXPECTED
