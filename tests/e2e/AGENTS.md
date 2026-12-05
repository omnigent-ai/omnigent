# `tests/e2e/`

These tests start a real `omnigent` server subprocess and are excluded from the
default pytest run (`addopts` in `pyproject.toml`). The opt-in flags, credential
routing, and per-binary skip reasons live on `tests/e2e/conftest.py` and on the
`pytest.skip` calls next to each test.

Root `AGENTS.md` owns when a suite is worth running. Do not start this suite
unless the current task asks for it.
