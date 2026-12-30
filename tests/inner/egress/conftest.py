from pathlib import Path

import pytest

from omnigent.inner.egress.ca import ensure_ca, ensure_ca_bundle


@pytest.fixture
def ca_paths(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Generate an isolated proxy CA and trusted upstream bundle."""
    cert_path, key_path = ensure_ca(cache_dir=tmp_path)
    return cert_path, key_path, ensure_ca_bundle(cert_path, cache_dir=tmp_path)


@pytest.fixture(autouse=True)
def clean_proxy_env(monkeypatch):
    """Keep ambient proxy env from routing egress tests through a real proxy."""
    for key in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.upper(), raising=False)
