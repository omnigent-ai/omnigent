"""Pre-launch model catalog for native agy, read from agy itself.

agy rejects model ids outside its own catalog, and Gemini service names
(``system.ai.gemini-3-1-pro``) don't map back to its spellings
(``gemini-3.1-pro-low``). So the picker asks agy:

- With an Omnigent Gemini credential, ``agy acp`` lists its built-in catalog in
  ``session/new`` once API-key auth is selected. The probe runs under a
  throwaway ``--gemini_dir`` so it never saves a conversation to the user's agy.
- On agy's own Google login, ``agy models`` prints the account's list.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import IO

from omnigent.harnesses.antigravity_native.credentials import (
    AntigravityCredentials,
    resolve_antigravity_credentials,
)
from omnigent.harnesses.antigravity_native.launch import agy_binary_path

_PROBE_TIMEOUT_S = 20.0
_CACHE_TTL_S = 600.0
# agy's ACP auth method for a Gemini API key (agy's own id, not Omnigent's).
_API_KEY_METHOD = "gemini-api-key"
_SIGNED_OUT_MARKER = "sign in"

_cache: dict[str, tuple[float, list[dict[str, object]]]] = {}
_cache_lock = threading.Lock()


class AgyModelCatalogError(RuntimeError):
    """agy could not report its model catalog."""


def agy_model_options() -> list[dict[str, object]]:
    """Return agy's model catalog as picker rows, cached for a few minutes.

    :returns: Rows ``{"id": "gemini-3.1-pro-low", "displayName": "Gemini 3.1
        Pro (Low)", "isDefault": False}``, none marked default; empty when agy is
        signed out and no Omnigent credential is configured.
    :raises AgyModelCatalogError: When agy is missing or the probe fails.
    """
    try:
        credentials = resolve_antigravity_credentials()
        binary = agy_binary_path()
    except Exception as exc:  # misconfigured provider or no agy: a failed lookup
        raise AgyModelCatalogError(str(exc)) from exc
    key = _cache_key(binary, credentials)
    with _cache_lock:
        cached = _cache.get(key)
        if cached is not None and time.monotonic() - cached[0] < _CACHE_TTL_S:
            return [dict(row) for row in cached[1]]
    if credentials is None:
        rows = _list_signed_in_models(binary)
    else:
        rows = probe_acp_model_catalog([binary], credentials.api_key)
    # An empty (signed-out) listing isn't cached, so a fresh agy login shows up at once.
    if rows:
        with _cache_lock:
            _cache[key] = (time.monotonic(), rows)
    return [dict(row) for row in rows]


def clear_agy_model_cache() -> None:
    """Drop cached catalogs (tests, and after the user changes credentials)."""
    with _cache_lock:
        _cache.clear()


def _cache_key(binary: str, credentials: AntigravityCredentials | None) -> str:
    """A non-secret fingerprint of what the catalog depends on."""
    if credentials is None:
        return f"{binary}|login"
    digest = hashlib.sha256(credentials.api_key.encode()).hexdigest()[:16]
    return f"{binary}|{credentials.profile or ''}|{credentials.base_url}|{digest}"


def _list_signed_in_models(binary: str) -> list[dict[str, object]]:
    """List models with ``agy models``; signed out yields no rows."""
    try:
        completed = subprocess.run(
            [binary, "models"],
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AgyModelCatalogError(f"agy models failed: {exc}") from exc
    if completed.returncode != 0:
        output = f"{completed.stdout}\n{completed.stderr}"
        if _SIGNED_OUT_MARKER in output.lower():
            return []
        raise AgyModelCatalogError(f"agy models exited with status {completed.returncode}")
    return parse_agy_model_list(completed.stdout)


def parse_agy_model_list(text: str) -> list[dict[str, object]]:
    """Parse ``agy models`` stdout: one ``<id>\t<display name>`` row per line.

    agy marks no default, so every row has ``isDefault`` False.
    """
    rows: list[dict[str, object]] = []
    for line in text.splitlines():
        model_id, _, label = line.strip().partition("\t")
        if not model_id or " " in model_id:
            continue
        rows.append({"id": model_id, "displayName": label.strip() or model_id, "isDefault": False})
    return rows


def probe_acp_model_catalog(
    command: list[str],
    api_key: str,
    *,
    timeout_s: float = _PROBE_TIMEOUT_S,
) -> list[dict[str, object]]:
    """Read agy's catalog from ``session/new`` over ACP, then stop the process.

    :param command: argv up to (not including) ``--gemini_dir``, e.g.
        ``["/usr/local/bin/agy"]``.
    :param api_key: The Gemini key agy authenticates with; the catalog itself is
        built in, so a Databricks placeholder key works.
    :param timeout_s: Bound on the whole exchange.
    :returns: Picker rows, none marked default (see :func:`_catalog_rows`).
    :raises AgyModelCatalogError: On a startup failure, RPC error, or timeout.
    """
    deadline = time.monotonic() + timeout_s
    with tempfile.TemporaryDirectory(prefix="omnigent-agy-models-") as scratch:
        workspace = Path(scratch, "workspace")
        workspace.mkdir()
        env = {**os.environ, "GEMINI_API_KEY": api_key}
        try:
            process = subprocess.Popen(
                [*command, "--gemini_dir", str(Path(scratch, "gemini")), "acp"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                cwd=workspace,
                env=env,
            )
        except OSError as exc:
            raise AgyModelCatalogError(f"could not start agy acp: {exc}") from exc
        try:
            client = _JsonRpcClient(process, deadline)
            client.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
            client.call("authenticate", {"methodId": _API_KEY_METHOD})
            session = client.call("session/new", {"cwd": str(workspace), "mcpServers": []})
        finally:
            _stop(process)
    return _catalog_rows(session.get("models"))


def _catalog_rows(models: object) -> list[dict[str, object]]:
    """Map ACP ``models.availableModels`` to picker rows.

    The scratch agy's ``currentModelId`` is agy's built-in default, not the
    user's configured one, so no row is marked default.
    """
    if not isinstance(models, dict):
        raise AgyModelCatalogError("agy reported no model catalog")
    rows: list[dict[str, object]] = []
    for entry in models.get("availableModels") or []:
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("modelId")
        if not isinstance(model_id, str) or not model_id:
            continue
        name = entry.get("name")
        rows.append(
            {
                "id": model_id,
                "displayName": name if isinstance(name, str) and name else model_id,
                "isDefault": False,
            }
        )
    return rows


class _JsonRpcClient:
    """Minimal newline-delimited JSON-RPC client over a child's stdio."""

    def __init__(self, process: subprocess.Popen[str], deadline: float) -> None:
        self._process = process
        self._deadline = deadline
        self._next_id = 0
        self._lines: queue.Queue[str | None] = queue.Queue()
        # A reader thread keeps the deadline enforceable on every platform.
        threading.Thread(target=self._pump, args=(process.stdout,), daemon=True).start()

    def _pump(self, stream: IO[str] | None) -> None:
        if stream is not None:
            for line in stream:
                self._lines.put(line)
        self._lines.put(None)

    def call(self, method: str, params: dict[str, object]) -> dict[str, object]:
        """Send one request and return its ``result``, skipping notifications."""
        self._next_id += 1
        request_id = self._next_id
        stdin = self._process.stdin
        if stdin is None:
            raise AgyModelCatalogError("agy acp has no stdin")
        try:
            stdin.write(
                json.dumps(
                    {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
                )
                + "\n"
            )
            stdin.flush()
        except OSError as exc:
            raise AgyModelCatalogError(f"agy acp exited before {method}") from exc
        while True:
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                raise AgyModelCatalogError(f"agy acp timed out waiting for {method}")
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                continue
            if line is None:
                raise AgyModelCatalogError(f"agy acp exited during {method}")
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict) or message.get("id") != request_id:
                continue
            if "error" in message:
                error = message["error"]
                detail = error.get("message") if isinstance(error, dict) else error
                raise AgyModelCatalogError(f"agy acp {method} failed: {detail}")
            result = message.get("result")
            return result if isinstance(result, dict) else {}


def _stop(process: subprocess.Popen[str]) -> None:
    """Kill the probe and reap it, closing its pipes."""
    with contextlib.suppress(OSError):
        process.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=5)
    for stream in (process.stdin, process.stdout):
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()
