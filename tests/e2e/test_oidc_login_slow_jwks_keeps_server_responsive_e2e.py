"""E2E: an OIDC sign-in against a slow identity provider doesn't freeze the server.

The OIDC callback validates the IdP's ``id_token``, which first fetches the IdP's
signing keys (its JWKS) over HTTP. That fetch is a blocking request with a 30 s
timeout. If it runs on the server's event loop, an IdP whose JWKS endpoint is
slow freezes every other request and socket message for as long as the fetch
takes, on every sign-in.

The server is real, in OIDC mode, and the IdP is a small fake run by the test: it
mints RS256 id_tokens at its token endpoint and serves the matching JWKS, waiting
the seconds in a delay file first. A server bootstrap records whether each JWKS
fetch ran on the event loop thread. The test signs in through the real
``/auth/login`` and ``/auth/callback`` routes while the JWKS is slow and a probe
GETs ``/health`` back to back. The sign-in must succeed, the slow JWKS fetch must
have happened during it, none may run on the loop, and every overlapping probe
call must answer within the limit.

Run:
    uv run --no-sync pytest \
        tests/e2e/test_oidc_login_slow_jwks_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import secrets
import threading
import time
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
from tests._helpers.server_runner import server_runner

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts: records the thread of every JWKS fetch.
_JWKS_FETCH_THREADS_BOOTSTRAP = """
import os
import threading
import time

import jwt
import uvicorn.server

_HITS_FILE = os.environ["E2E_JWKS_FETCH_HITS_FILE"]
_loop_threads = set()
_fetch_data = jwt.PyJWKClient.fetch_data


def _recording_fetch_data(self, *args, **kwargs):
    where = "loop" if threading.get_ident() in _loop_threads else "worker"
    with open(_HITS_FILE, "a") as hits:
        hits.write(f"{time.time()} {where}\\n")
    return _fetch_data(self, *args, **kwargs)


jwt.PyJWKClient.fetch_data = _recording_fetch_data

_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.add(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""
_CLIENT_ID = "e2e-client"
_KID = "e2e-key-1"
_JWKS_DELAY_S = 1.5
# A healthy call answers in milliseconds meanwhile; a JWKS fetch on the loop
# holds every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5


class _FakeIdp:
    """A token endpoint and a JWKS endpoint, the JWKS slowed by a delay file."""

    def __init__(self, delay_file: Path) -> None:
        self.delay_file = delay_file
        self.jwks_requests = 0
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self._key.public_key()))
        self._jwks = {"keys": [{**public, "kid": _KID, "use": "sig", "alg": "RS256"}]}
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def _id_token(self) -> str:
        now = int(time.time())
        claims = {
            "iss": self.url,
            "aud": _CLIENT_ID,
            "sub": "e2e-user",
            "email": "e2e-user@example.com",
            "email_verified": True,
            "iat": now,
            "exp": now + 600,
        }
        return jwt.encode(claims, self._key, algorithm="RS256", headers={"kid": _KID})

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        idp = self

        class Handler(BaseHTTPRequestHandler):
            def _send_json(self, payload: dict[str, object]) -> None:
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path != "/token":
                    self.send_error(404)
                    return
                self._send_json(
                    {
                        "id_token": idp._id_token(),
                        "access_token": secrets.token_hex(16),
                        "token_type": "Bearer",
                        "expires_in": 600,
                    }
                )

            def do_GET(self) -> None:
                if self.path != "/jwks":
                    self.send_error(404)
                    return
                idp.jwks_requests += 1
                try:
                    delay = float(idp.delay_file.read_text())
                except (FileNotFoundError, ValueError):
                    delay = 0.0
                time.sleep(delay)
                self._send_json(idp._jwks)

            def log_message(self, format: str, *args: object) -> None:
                return

        return Handler

    @contextmanager
    def running(self) -> Iterator[_FakeIdp]:
        thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        thread.start()
        try:
            yield self
        finally:
            self._server.shutdown()
            self._server.server_close()


def _hits(path: Path) -> list[tuple[float, str]]:
    """The bootstrap's record of each JWKS fetch: ``(wall time, loop|worker)``."""
    if not path.exists():
        return []
    rows = (line.split() for line in path.read_text().splitlines() if line.strip())
    return [(float(at), where) for at, where in rows]


def _sign_in(base_url: str) -> httpx.Response:
    """Run one browser sign-in: ``/auth/login``, then the IdP's redirect to ``/auth/callback``."""
    with httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as browser:
        login = browser.get("/auth/login", follow_redirects=False)
        assert login.status_code in (302, 303, 307), login.text
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(login.headers["location"]).query)
        return browser.get(
            "/auth/callback",
            params={"code": secrets.token_hex(8), "state": query["state"][0]},
            follow_redirects=False,
        )


def test_an_oidc_sign_in_with_a_slow_jwks_keeps_other_requests_fast(tmp_path: Path) -> None:
    delay_file = tmp_path / "jwks-delay-seconds"
    hits_file = tmp_path / "jwks-fetch-hits"
    with _FakeIdp(delay_file).running() as idp:
        with server_runner(
            tmp_path / "stack",
            server_bootstrap=_JWKS_FETCH_THREADS_BOOTSTRAP,
            server_env={
                "E2E_JWKS_FETCH_HITS_FILE": str(hits_file),
                "OMNIGENT_AUTH_PROVIDER": "oidc",
                "OMNIGENT_OIDC_ISSUER": idp.url,
                "OMNIGENT_OIDC_CLIENT_ID": _CLIENT_ID,
                "OMNIGENT_OIDC_CLIENT_SECRET": "e2e-secret",
                "OMNIGENT_OIDC_REDIRECT_URI": "http://127.0.0.1/auth/callback",
                "OMNIGENT_OIDC_COOKIE_SECRET": secrets.token_hex(32),
                "OMNIGENT_OIDC_AUTHORIZATION_ENDPOINT": f"{idp.url}/authorize",
                "OMNIGENT_OIDC_TOKEN_ENDPOINT": f"{idp.url}/token",
                "OMNIGENT_OIDC_JWKS_URI": f"{idp.url}/jwks",
            },
            server_cwd=_REPO,
            health_timeout=300,
        ) as stack:
            with (
                rest_probe(stack.base_url, "/health") as health_call,
                ResponsivenessProbe(health_call, name="health") as health,
            ):
                health.wait_for_samples(5)
                delay_file.write_text(str(_JWKS_DELAY_S))
                jwks_before = idp.jwks_requests
                started, started_wall = ResponsivenessProbe.mark(), time.time()
                try:
                    callback = _sign_in(stack.base_url)
                    ended, ended_wall = ResponsivenessProbe.mark(), time.time()
                finally:
                    delay_file.unlink(missing_ok=True)
                window = health.window(started, ended, label="GET /health while signing in")
            jwks_during = idp.jwks_requests - jwks_before

    # Positive evidence: the sign-in succeeded (a session cookie and a redirect
    # back into the app), and it fetched the slow JWKS during the request.
    assert callback.status_code == 302, callback.text
    assert "set-cookie" in callback.headers, callback.headers
    assert jwks_during >= 1, "the sign-in never fetched the IdP's JWKS"
    during = [where for at, where in _hits(hits_file) if started_wall <= at <= ended_wall]
    assert during, "no JWKS fetch was recorded during the sign-in"
    print(json.dumps(window.as_dict()))
    print(json.dumps({"jwks_fetches": during}))
    on_loop = during.count("loop")
    assert on_loop == 0, (
        f"JWKS fetches on the event loop while signing in: {on_loop} (expected 0); "
        f"all: {during}\n{window.describe()}"
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
