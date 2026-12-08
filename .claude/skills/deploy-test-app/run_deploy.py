"""Run a staged deploy.py unchanged, pinning the app lockfile to PyPI URLs.

Usage: python run_deploy.py deploy/databricks/deploy.py [deploy.py arguments]

When the local uv config's default index is a PyPI mirror, `uv lock` records
that mirror's URLs even though deploy.py asks for PyPI. The Apps runtime can't
reliably download from those URLs, so after deploy.py locks, every mirror URL
is rewritten to the PyPI URL for the same file. The runtime still checks each
file's hash.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

PYPI_SIMPLE = "https://pypi.org/simple"
PYPI_FILES = "https://files.pythonhosted.org/packages/"


def pin_lock_to_pypi(lock_text: str) -> str:
    """Point every registry package in a uv.lock at PyPI instead of a mirror."""
    for registry in set(re.findall(r'registry = "([^"]+)"', lock_text)) - {PYPI_SIMPLE}:
        base = registry.rstrip("/").removesuffix("/simple")
        lock_text = lock_text.replace(f'registry = "{registry}"', f'registry = "{PYPI_SIMPLE}"')
        lock_text = lock_text.replace(f'url = "{base}/packages/', f'url = "{PYPI_FILES}')
    stray = [
        url for url in re.findall(r'url = "([^"]+)"', lock_text) if not url.startswith(PYPI_FILES)
    ]
    if stray:
        raise SystemExit(f"uv.lock has file URLs outside PyPI: {stray[:3]}")
    return lock_text


def main() -> int:
    deploy_py = Path(sys.argv[1]).resolve()
    spec = importlib.util.spec_from_file_location("deploy", deploy_py)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {deploy_py}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["deploy"] = module
    spec.loader.exec_module(module)

    run_uv_lock = module.run_uv_lock

    def run_uv_lock_pinned(src: Path) -> None:
        run_uv_lock(src)
        lock = Path(src) / "uv.lock"
        lock.write_text(pin_lock_to_pypi(lock.read_text()))
        print("[deploy-test-app] pinned src/uv.lock file URLs to PyPI", flush=True)

    module.run_uv_lock = run_uv_lock_pinned
    sys.argv = [str(deploy_py), *sys.argv[2:]]
    return module.main()


if __name__ == "__main__":
    sys.exit(main())
