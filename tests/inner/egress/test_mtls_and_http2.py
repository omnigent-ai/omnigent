"""Unit tests for parent-held mTLS credentials, scoped CIDRs, and HTTP/2 + gRPC MITM."""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import ssl
import threading
from pathlib import Path

import h2.config
import h2.connection
import h2.errors
import h2.events
import pytest

from omnigent.errors import OmnigentError
from omnigent.inner.claude_model_access import ClaudeModelAccess
from omnigent.inner.credential_proxy import (
    CredentialSourceUnavailable,
    MtlsContextProvider,
    MtlsIdentityRule,
    prepare_credential_proxy_runtime,
)
from omnigent.inner.datamodel import (
    CredentialSourceSpec,
    MtlsCredentialEntry,
)
from omnigent.inner.egress import controller
from omnigent.inner.egress.ca import ensure_ca, ensure_ca_bundle
from omnigent.inner.egress.http2 import (
    H2RequestRejected,
    build_h2_error_response,
    parse_h2_authority,
    validate_h2_request_headers,
)
from omnigent.inner.egress.proxy import EgressProxy
from omnigent.inner.egress.rules import parse_rules
from omnigent.inner.sandbox import (
    SandboxPolicy,
    protect_rotating_credential_source,
    protect_trust_anchor_source,
)
from omnigent.inner.tcp_egress_policy import parse_allowed_cidrs
from omnigent.runner._entry import _apply_host_credential_sources
from omnigent.server.bundles import validate_agent_bundle
from omnigent.spec.parser import _parse_credential_proxy, _parse_os_env_sandbox
from tests._helpers.egress_h2 import (
    h2_client_exchange,
    h2_client_multi_stream_exchange,
    h2_client_paused_stream_non_starvation,
    h2_client_reset_and_continue,
    h2_client_reset_buffered_upload,
    h2_client_response_credit_recovery,
    h2_client_stalled_admission_liveness,
    resolve_to_ips,
    unused_tcp_port,
)
from tests._helpers.egress_h2 import (
    https_connect_request as _https_connect_request,
)
from tests._helpers.egress_h2 import (
    plain_http_proxy_request as _plain_http_proxy_request,
)
from tests._helpers.egress_pki import (
    generate_mtls_ca,
    issue_mtls_leaf,
    peer_common_name,
    write_combined_pem,
)
from tests._helpers.session import bundle_files


def _make_bundle(yaml_text: str) -> bytes:
    return bundle_files({"config.yaml": yaml_text.encode("utf-8")})


def _require_event(event: threading.Event, timeout: float = 5.0) -> None:
    assert event.wait(timeout=timeout), "timed out waiting for synchronization event"


# ------------------------------------------------------------------
# 1. Policy & parser validation
# ------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["linux_bwrap", "darwin_seatbelt"])
def test_parser_accepts_mtls_on_both_backends(backend: str) -> None:
    raw = {
        "type": backend,
        "egress_rules": [
            "POST cache.internal.example.com:444/build.bazel.remote.asset.v1.Fetch/**",
            "GET api.internal.example.com/api/v1/**",
        ],
        "credential_proxy": [
            {
                "type": "mtls",
                "target": "cache.internal.example.com:444",
                "cert_file": "/etc/example/client.crt",
                "key_file": "/etc/example/client.key",
                "ca_file": "/etc/example/upstream-ca.pem",
                "allowed_cidrs": ["10.0.0.0/8"],
            },
            {
                "type": "mtls",
                "target": "api.internal.example.com",
                "cert_file": "/etc/example/combined.pem",
            },
        ],
    }
    spec = _parse_os_env_sandbox(raw)
    assert spec is not None
    assert spec.credential_proxy is not None
    assert len(spec.credential_proxy.mtls) == 2

    first, second = spec.credential_proxy.mtls
    assert first == MtlsCredentialEntry(
        host="cache.internal.example.com",
        port=444,
        cert_file="/etc/example/client.crt",
        key_file="/etc/example/client.key",
        ca_file="/etc/example/upstream-ca.pem",
        allowed_cidrs=("10.0.0.0/8",),
    )
    assert second == MtlsCredentialEntry(
        host="api.internal.example.com",
        port=443,
        cert_file="/etc/example/combined.pem",
        key_file=None,
        ca_file=None,
        allowed_cidrs=(),
    )


def test_parser_mtls_allows_same_host_different_ports_and_rejects_duplicate() -> None:
    parsed = _parse_credential_proxy(
        [
            {"type": "mtls", "target": "svc.example.com:443", "cert_file": "/etc/a.crt"},
            {"type": "mtls", "target": "svc.example.com:444", "cert_file": "/etc/b.crt"},
        ]
    )
    assert parsed is not None
    assert [(m.host, m.port) for m in parsed.mtls] == [
        ("svc.example.com", 443),
        ("svc.example.com", 444),
    ]

    with pytest.raises(OmnigentError, match="more than once"):
        _parse_credential_proxy(
            [
                {"type": "mtls", "target": "svc.example.com", "cert_file": "/etc/a.crt"},
                {"type": "mtls", "target": "svc.example.com:443", "cert_file": "/etc/b.crt"},
            ]
        )


@pytest.mark.parametrize(
    "bad_entry",
    [
        {"type": "mtls", "target": "svc.example.com"},
        {"type": "mtls", "target": "svc.example.com", "cert_file": "relative/client.crt"},
        {"type": "mtls", "target": "*.example.com:444", "cert_file": "/etc/client.crt"},
        {"type": "mtls", "target": "svc.example.com:0", "cert_file": "/etc/client.crt"},
        {"type": "mtls", "target": "svc.example.com:70000", "cert_file": "/etc/client.crt"},
        {
            "type": "mtls",
            "target": "svc.example.com",
            "cert_file": "/etc/client.crt",
            "identity": "named",
        },
        {
            "type": "mtls",
            "target": "svc.example.com",
            "identity": "named",
            "key_file": "/etc/client.key",
        },
        {"type": "mtls", "target": "svc.example.com", "identity": "../escape"},
        {
            "type": "mtls",
            "target": "svc.example.com",
            "cert_file": "/etc/client.crt",
            "source": {"env": "TOKEN"},
        },
        {
            "type": "mtls",
            "target": "cache.internal.example.com:444",
            "cert_file": "/etc/client.crt",
            "allowed_cidrs": ["169.254.169.254/32"],
        },
    ],
)
def test_parser_rejects_invalid_mtls_entries(bad_entry: dict[str, object]) -> None:
    with pytest.raises(OmnigentError):
        _parse_credential_proxy([bad_entry])


@pytest.mark.parametrize(
    "blocked_cidr",
    [
        "::1/128",
        "169.254.0.0/16",
        "169.254.0.0/15",
        "169.254.169.254/32",
        "168.63.129.16/32",
        "::/0",
        "::ffff:10.0.0.0/104",
        "64:ff9b::/96",
        "64:ff9b::/64",
        "64:ff9b::7f00:1/128",
        "64:ff9b::a9fe:a9fe/128",
        "64:ff9b::a83f:8110/128",
    ],
)
def test_parse_allowed_cidrs_rejects_overlap_and_mapped_ranges(blocked_cidr: str) -> None:
    with pytest.raises(OmnigentError, match="blocked or unrestricted"):
        parse_allowed_cidrs([blocked_cidr], label="test")


@pytest.mark.asyncio
async def test_nat64_addresses_are_blocked_and_not_public(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ipaddress

    from omnigent.inner.tcp_egress_policy import is_blocked_tcp_address, is_public_tcp_address

    # Embedded blocked IPv4 (IMDS, loopback) and local-use NAT64 remain blocked.
    for addr_str in (
        "64:ff9b::a9fe:a9fe",
        "64:ff9b::7f00:1",
        "64:ff9b:1::a9fe:a9fe",
    ):
        addr = ipaddress.ip_address(addr_str)
        assert is_blocked_tcp_address(addr) is True
        assert is_public_tcp_address(addr) is False

    # Embedded RFC 1918 private IPv4 (10.0.0.1) is non-public by default, while a
    # scoped private NAT64 CIDR is accepted by parse_allowed_cidrs.
    priv_nat64 = ipaddress.ip_address("64:ff9b::a00:1")
    assert is_blocked_tcp_address(priv_nat64) is False
    assert is_public_tcp_address(priv_nat64) is False
    assert parse_allowed_cidrs(["64:ff9b::a00:0/104"], label="test") == ("64:ff9b::a00:0/104",)

    # Embedded public IPv4 (93.184.216.34) stays permitted on DNS64/NAT64 networks
    # and retains its original IPv6 address when pinned by EgressProxy.
    pub_nat64 = ipaddress.ip_address("64:ff9b::5db8:d822")
    assert is_blocked_tcp_address(pub_nat64) is False
    assert is_public_tcp_address(pub_nat64) is True

    proxy_ca_cert, proxy_ca_key = ensure_ca(cache_dir=tmp_path / "nat64-ca")
    proxy = EgressProxy(
        parse_rules(["GET public.example.test/**"]),
        proxy_ca_cert,
        proxy_ca_key,
        block_private_destinations=True,
    )
    monkeypatch.setattr(
        asyncio.get_running_loop(), "getaddrinfo", resolve_to_ips(["64:ff9b::5db8:d822"])
    )
    assert await proxy._assert_destination_allowed("public.example.test", 443) == (
        "64:ff9b::5db8:d822"
    )
    monkeypatch.setattr(
        asyncio.get_running_loop(), "getaddrinfo", resolve_to_ips(["64:ff9b::a9fe:a9fe"])
    )
    with pytest.raises(PermissionError, match="blocked"):
        await proxy._assert_destination_allowed("public.example.test", 443)


def test_uploaded_bundle_rejects_literal_mtls_paths_and_resolves_host_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    literal_yaml = """
spec_version: 1
name: mtls-literal
executor:
  type: claude_sdk
os_env:
  sandbox:
    type: linux_bwrap
    egress_rules:
      - "POST cache.internal.example.com:444/pkg.Svc/**"
    credential_proxy:
      - type: mtls
        target: cache.internal.example.com:444
        cert_file: /etc/secret/client.crt
        key_file: /etc/secret/client.key
"""
    # An upload may not configure a credential proxy at all, so the mTLS
    # checks below run on the stored-bundle path (allow_credential_proxy=True).
    with pytest.raises(OmnigentError, match="may not configure a credential proxy"):
        validate_agent_bundle(_make_bundle(literal_yaml), enforce_handler_allowlist=True)
    with pytest.raises(OmnigentError, match="uploaded agent bundle may not declare host path"):
        validate_agent_bundle(
            _make_bundle(literal_yaml), enforce_handler_allowlist=True, allow_credential_proxy=True
        )

    identity_yaml = """
spec_version: 1
name: mtls-named
executor:
  type: claude_sdk
os_env:
  sandbox:
    type: linux_bwrap
    egress_rules:
      - "POST cache.internal.example.com:444/pkg.Svc/**"
    credential_proxy:
      - type: mtls
        target: cache.internal.example.com:444
        identity: remote-cache
"""
    spec = validate_agent_bundle(
        _make_bundle(identity_yaml), enforce_handler_allowlist=True, allow_credential_proxy=True
    )
    assert spec.os_env is not None and spec.os_env.sandbox is not None
    assert spec.os_env.sandbox.credential_proxy is not None
    assert spec.os_env.sandbox.credential_proxy.mtls[0].identity == "remote-cache"
    assert spec.os_env.sandbox.credential_proxy.mtls[0].cert_file is None

    # Unresolved identity must fail closed if the runtime tries to prepare it directly.
    with pytest.raises(ValueError, match="was not resolved"):
        prepare_credential_proxy_runtime(spec.os_env.sandbox.credential_proxy, parent_env={})

    config_home = tmp_path / "config-home"
    config_home.mkdir()
    config_file = config_home / "config.yaml"
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))

    # Missing host identity fails closed.
    config_file.write_text("runner: {}\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not configured on this host"):
        _apply_host_credential_sources(spec)

    # Host identity without explicit targets is rejected so bundles cannot redirect host certs.
    config_file.write_text(
        """
runner:
  credential_sources:
    mtls:
      remote-cache:
        cert_file: /opt/certs/client.crt
""",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match=r"targets must be a non-empty list"):
        _apply_host_credential_sources(spec)

    # Target outside the host identity's allowlist fails closed.
    config_file.write_text(
        """
runner:
  credential_sources:
    mtls:
      remote-cache:
        cert_file: /opt/certs/client.crt
        targets: ["other.internal.example.com:444"]
""",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="is not allowed by"):
        _apply_host_credential_sources(spec)

    # Spec CIDR wider than host CIDR fails closed.
    wide_spec = validate_agent_bundle(
        _make_bundle(identity_yaml + '        allowed_cidrs: ["10.0.0.0/8"]\n'),
        enforce_handler_allowlist=True,
        allow_credential_proxy=True,
    )
    config_file.write_text(
        """
runner:
  credential_sources:
    mtls:
      remote-cache:
        cert_file: /opt/certs/client.crt
        allowed_cidrs: ["10.1.0.0/16"]
        targets: ["cache.internal.example.com:444"]
""",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="exceeds"):
        _apply_host_credential_sources(wide_spec)

    # Empty host allowed_cidrs means public-only; bundle cannot add RFC1918 ranges
    # or bypass it by enabling global egress_allow_private_destinations: true.
    ca_cert, ca_key, _ = generate_mtls_ca(tmp_path / "pub-ca")
    pub_cert, pub_key = issue_mtls_leaf(
        tmp_path / "pub-ca", ca_cert, ca_key, common_name="pub-client", client_auth=True
    )
    config_file.write_text(
        f"""
runner:
  credential_sources:
    mtls:
      remote-cache:
        cert_file: {pub_cert}
        key_file: {pub_key}
        targets: ["cache.internal.example.com:444"]
""",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="exceeds"):
        _apply_host_credential_sources(wide_spec)

    priv_bundle_spec = validate_agent_bundle(
        _make_bundle(
            identity_yaml.replace(
                "    type: linux_bwrap\n",
                "    type: linux_bwrap\n    egress_allow_private_destinations: true\n",
            )
        ),
        enforce_handler_allowlist=True,
        allow_credential_proxy=True,
    )
    _apply_host_credential_sources(priv_bundle_spec)
    assert priv_bundle_spec.os_env is not None and priv_bundle_spec.os_env.sandbox is not None
    assert priv_bundle_spec.os_env.sandbox.credential_proxy is not None
    pub_runtime = prepare_credential_proxy_runtime(
        priv_bundle_spec.os_env.sandbox.credential_proxy, parent_env={}
    )
    proxy_ca_cert, proxy_ca_key = ensure_ca(cache_dir=tmp_path / "pub-proxy-ca")
    pub_proxy = EgressProxy(
        parse_rules(["POST cache.internal.example.com:444/pkg.Svc/**"]),
        proxy_ca_cert,
        proxy_ca_key,
        block_private_destinations=False,
        mtls_identities=pub_runtime.mtls_identities,
    )

    async def _check_public_only_ceiling() -> None:
        monkeypatch.setattr(
            asyncio.get_running_loop(), "getaddrinfo", resolve_to_ips(["10.1.2.3"])
        )
        with pytest.raises(PermissionError, match="non-public"):
            await pub_proxy._assert_destination_allowed("cache.internal.example.com", 444)

    asyncio.run(_check_public_only_ceiling())

    # Matching host identity resolves cert/key/ca and inherits host allowed_cidrs.
    config_file.write_text(
        """
runner:
  credential_sources:
    mtls:
      remote-cache:
        cert_file: /opt/certs/client.crt
        key_file: /opt/certs/client.key
        ca_file: /opt/certs/ca.pem
        allowed_cidrs: ["10.0.0.0/8"]
        targets: ["cache.internal.example.com:444"]
""",
        encoding="utf-8",
    )
    _apply_host_credential_sources(spec)
    resolved = spec.os_env.sandbox.credential_proxy.mtls[0]
    assert resolved.cert_file == "/opt/certs/client.crt"
    assert resolved.key_file == "/opt/certs/client.key"
    assert resolved.ca_file == "/opt/certs/ca.pem"
    assert resolved.allowed_cidrs == ("10.0.0.0/8",)


# ------------------------------------------------------------------
# 2. Source protection, CA trust-anchor protection & live rotation
# ------------------------------------------------------------------


def test_mtls_source_and_ca_protection_rejects_overlapping_grants(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    ca_cert, ca_key, ca_path = generate_mtls_ca(secrets_dir)
    cert_path, key_path = issue_mtls_leaf(
        secrets_dir, ca_cert, ca_key, common_name="client", client_auth=True
    )

    policy_read_overlap = SandboxPolicy(
        backend_type="darwin_seatbelt",
        active=True,
        read_roots=[secrets_dir],
        write_roots=[workspace],
        write_files=[],
        allow_network=False,
    )
    with pytest.raises(ValueError, match="sandbox-readable paths"):
        MtlsContextProvider(
            str(cert_path), key_file=str(key_path), sandbox=policy_read_overlap, cwd=workspace
        )

    policy_write_overlap = SandboxPolicy(
        backend_type="darwin_seatbelt",
        active=True,
        read_roots=[],
        write_roots=[workspace, secrets_dir],
        write_files=[],
        allow_network=False,
    )
    with pytest.raises(ValueError, match="sandbox-writable paths"):
        MtlsContextProvider(
            str(cert_path), key_file=str(key_path), sandbox=policy_write_overlap, cwd=workspace
        )

    # A sandbox-writable CA file would let the sandbox inject its own upstream CA.
    writable_ca = workspace / "upstream-ca.pem"
    writable_ca.write_bytes(ca_path.read_bytes())
    policy_safe = SandboxPolicy(
        backend_type="darwin_seatbelt",
        active=True,
        read_roots=[],
        write_roots=[workspace],
        write_files=[],
        allow_network=False,
    )
    with pytest.raises(ValueError, match="sandbox-writable paths"):
        protect_trust_anchor_source(str(writable_ca), policy_safe)
    with pytest.raises(ValueError, match="absolute path"):
        protect_trust_anchor_source("relative/ca.pem", policy_safe)
    hardlink_ca = tmp_path / "hardlinked-ca.pem"
    os.link(ca_path, hardlink_ca)
    with pytest.raises(ValueError, match="hard-linked"):
        protect_trust_anchor_source(str(hardlink_ca), policy_safe)
    hardlink_ca.unlink()

    provider = MtlsContextProvider(
        str(cert_path),
        key_file=str(key_path),
        ca_file=str(ca_path),
        sandbox=policy_safe,
        cwd=workspace,
    )
    assert provider.get_ssl_context() is not None
    assert policy_safe.credential_source_paths is not None
    assert cert_path.resolve() in policy_safe.credential_source_paths
    assert key_path.resolve() in policy_safe.credential_source_paths

    # Symlink-rotated certs protect their dedicated non-symlink rotation directory
    # upfront so Seatbelt denies future replacement targets, and reject broad roots.
    rot_dir = tmp_path / "rot-certs"
    v1_dir = rot_dir / "v1"
    v2_dir = rot_dir / "v2"
    v1_cert, v1_key = issue_mtls_leaf(
        v1_dir, ca_cert, ca_key, common_name="rot-v1", client_auth=True, prefix="client"
    )
    v2_cert, v2_key = issue_mtls_leaf(
        v2_dir, ca_cert, ca_key, common_name="rot-v2", client_auth=True, prefix="client"
    )
    del v1_cert, v1_key, v2_cert, v2_key
    current_link = rot_dir / "current"
    current_link.symlink_to(v1_dir)
    rot_policy = SandboxPolicy(
        backend_type="darwin_seatbelt",
        active=True,
        read_roots=[],
        write_roots=[workspace],
        write_files=[],
        allow_network=False,
    )
    rot_provider = MtlsContextProvider(
        str(current_link / "client.crt"),
        key_file=str(current_link / "client.key"),
        sandbox=rot_policy,
        cwd=workspace,
    )
    assert rot_policy.credential_source_paths is not None
    assert rot_dir.resolve() in rot_policy.credential_source_paths
    # Repointing the symlink outside rot_dir must fail closed on reload.
    outside_dir = tmp_path / "outside-certs"
    issue_mtls_leaf(
        outside_dir, ca_cert, ca_key, common_name="outside", client_auth=True, prefix="client"
    )
    next_link = rot_dir / "current.next"
    next_link.symlink_to(outside_dir)
    next_link.replace(current_link)
    with pytest.raises(CredentialSourceUnavailable):
        rot_provider.get_ssl_context()
    # A symlink whose rotation root collides with cwd/workspace is rejected at startup.
    bad_link = tmp_path / "bad-current"
    bad_link.symlink_to(v1_dir)
    with pytest.raises(ValueError, match="conflicts with grant"):
        protect_rotating_credential_source(
            CredentialSourceSpec(kind="file", path=str(bad_link / "client.key")),
            rot_policy,
            cwd=workspace,
        )
    # Platform root aliases (/var, /tmp, /etc, /home) above a non-rotating cert must not
    # be misclassified as broad rotation roots.
    from omnigent.inner.sandbox import _OS_PLATFORM_SYMLINKS

    assert Path("/home") in _OS_PLATFORM_SYMLINKS
    if Path("/tmp").is_symlink() and str(cert_path).startswith("/private/tmp/"):
        aliased = Path("/tmp") / cert_path.relative_to("/private/tmp")
        canonical_alias, boundary_alias = protect_rotating_credential_source(
            CredentialSourceSpec(kind="file", path=str(aliased)),
            rot_policy,
            cwd=workspace,
        )
        assert canonical_alias == cert_path.resolve()
        assert boundary_alias == cert_path.resolve()


def test_mtls_context_provider_reloads_on_rotation_and_fails_closed_on_corruption(
    tmp_path: Path,
) -> None:
    from cryptography.hazmat.primitives import serialization

    # Missing, corrupt, and passphrase-encrypted private keys fail closed immediately
    # at startup (never prompting interactively on a TTY).
    with pytest.raises(ValueError, match="failed to load mTLS"):
        MtlsContextProvider(str(tmp_path / "missing.crt"))

    bad = tmp_path / "corrupt.pem"
    bad.write_text("not-a-pem", encoding="utf-8")
    with pytest.raises(ValueError, match="failed to load mTLS"):
        MtlsContextProvider(str(bad))

    ca_cert, ca_key, ca_path = generate_mtls_ca(tmp_path)
    cert_v1, key_v1 = issue_mtls_leaf(
        tmp_path, ca_cert, ca_key, common_name="client-v1", client_auth=True, prefix="v1"
    )
    cert_v2, key_v2 = issue_mtls_leaf(
        tmp_path, ca_cert, ca_key, common_name="client-v2", client_auth=True, prefix="v2"
    )
    encrypted_key = tmp_path / "encrypted.key"
    plain_key_obj = serialization.load_pem_private_key(key_v1.read_bytes(), password=None)
    encrypted_key.write_bytes(
        plain_key_obj.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"test-passphrase"),
        )
    )
    with pytest.raises(ValueError, match="encrypted mTLS private keys are not supported"):
        MtlsContextProvider(str(cert_v1), key_file=str(encrypted_key))

    active_cert = tmp_path / "active.crt"
    active_key = tmp_path / "active.key"
    active_cert.write_bytes(cert_v1.read_bytes())
    active_key.write_bytes(key_v1.read_bytes())

    provider = MtlsContextProvider(
        str(active_cert), key_file=str(active_key), ca_file=str(ca_path)
    )
    ctx1 = provider.get_ssl_context()
    assert provider.get_ssl_context() is ctx1

    # Rotate via temp-file + replace to simulate atomic cert-rotator inode swap.
    tmp_cert = tmp_path / "active.crt.new"
    tmp_key = tmp_path / "active.key.new"
    tmp_cert.write_bytes(cert_v2.read_bytes())
    tmp_key.write_bytes(key_v2.read_bytes())
    tmp_cert.replace(active_cert)
    tmp_key.replace(active_key)

    ctx2 = provider.get_ssl_context()
    assert ctx2 is not ctx1

    # CA-only rotation reloads trust anchors; corrupting or removing ca_file fails closed.
    _, _, ca2_path = generate_mtls_ca(tmp_path / "ca2", "rotated-ca")
    tmp_ca = tmp_path / "ca.pem.new"
    tmp_ca.write_bytes(ca2_path.read_bytes())
    tmp_ca.replace(ca_path)
    ctx3 = provider.get_ssl_context()
    assert ctx3 is not ctx2

    ca_path.write_text("corrupt-ca", encoding="utf-8")
    with pytest.raises(CredentialSourceUnavailable):
        provider.get_ssl_context()

    ca_path.unlink()
    with pytest.raises(CredentialSourceUnavailable):
        provider.get_ssl_context()

    # Restore valid ca_file, then verify corrupting cert_file also fails closed.
    ca_path.write_bytes(ca2_path.read_bytes())
    ctx4 = provider.get_ssl_context()
    assert ctx4 is not ctx3

    active_cert.write_text("corrupt", encoding="utf-8")
    with pytest.raises(CredentialSourceUnavailable):
        provider.get_ssl_context()


def test_apply_egress_env_sets_grpc_roots_and_controller_requires_auth_for_mtls(
    tmp_path: Path,
) -> None:
    import sys

    env: dict[str, str] = {}
    bundle = tmp_path / "ca-bundle.pem"
    controller.apply_egress_env(env, relay_port=12345, ca_bundle_path=bundle, auth_token=None)
    assert env["GRPC_DEFAULT_SSL_ROOTS_FILE_PATH"] == str(bundle)
    assert env["SSL_CERT_FILE"] == str(bundle)
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:12345"

    if sys.platform == "win32":
        pytest.skip("start_egress_proxy requires POSIX")
    ca_cert, ca_key, _ = generate_mtls_ca(tmp_path)
    cert_path, key_path = issue_mtls_leaf(
        tmp_path, ca_cert, ca_key, common_name="client", client_auth=True
    )
    combined = write_combined_pem(cert_path, key_path, tmp_path / "combined.pem")
    provider = MtlsContextProvider(str(combined))
    with pytest.raises(ValueError, match="mTLS identities require proxy authentication"):
        controller.start_egress_proxy(
            rules=["POST cache.internal.example.com:444/**"],
            tmpdir=tmp_path,
            allow_private_destinations=False,
            require_auth=False,
            mtls_identities=[
                MtlsIdentityRule(
                    host="cache.internal.example.com", port=444, context_provider=provider
                )
            ],
        )


def test_claude_model_relay_rejects_mtls_overlapping_model_host(tmp_path: Path) -> None:
    proxy_ca_cert, proxy_ca_key = ensure_ca(cache_dir=tmp_path / "proxy-ca")
    proxy_bundle = ensure_ca_bundle(proxy_ca_cert, cache_dir=tmp_path / "proxy-ca")
    ca_cert, ca_key, _ = generate_mtls_ca(tmp_path / "mtls-ca")
    cert_path, key_path = issue_mtls_leaf(
        tmp_path / "mtls-ca", ca_cert, ca_key, common_name="client", client_auth=True
    )
    provider = MtlsContextProvider(str(cert_path), key_file=str(key_path))
    access = ClaudeModelAccess("https://model.example.com", "x-api-key", lambda: "secret")
    with pytest.raises(ValueError, match="cannot overlap the Claude model host"):
        access.create_proxy(
            parse_rules(["* model.example.com/**"]),
            proxy_ca_cert,
            proxy_ca_key,
            upstream_ca_bundle=proxy_bundle,
            mtls_identities=[
                MtlsIdentityRule(host="model.example.com", port=443, context_provider=provider)
            ],
        )


# ------------------------------------------------------------------
# 3. HTTP/2 & gRPC header validation and error framing
# ------------------------------------------------------------------


def test_h2_authority_binding_and_grpc_error_formatting() -> None:
    parsed = validate_h2_request_headers(
        [
            (b":method", b"POST"),
            (b":scheme", b"https"),
            (b":authority", b"cache.internal.example.com:444"),
            (b":path", b"/build.bazel.remote.asset.v1.Fetch/FetchBlob"),
            (b"content-type", b"application/grpc+proto"),
            (b"proxy-authorization", b"Basic secret"),
        ],
        connect_host="cache.internal.example.com",
        connect_port=444,
    )
    assert parsed.method == "POST"
    assert parsed.path == "/build.bazel.remote.asset.v1.Fetch/FetchBlob"
    assert parsed.is_grpc is True
    assert all(name != b"proxy-authorization" for name, _ in parsed.regular_headers)

    # Content-Type prefix confusion like application/grpcfoo must not count as gRPC.
    non_grpc = validate_h2_request_headers(
        [
            (b":method", b"POST"),
            (b":scheme", b"https"),
            (b":authority", b"cache.internal.example.com:444"),
            (b":path", b"/pkg.Svc/Call"),
            (b"content-type", b"application/grpcfoo"),
        ],
        connect_host="cache.internal.example.com",
        connect_port=444,
    )
    assert non_grpc.is_grpc is False

    # Duplicate content-type headers mixing gRPC and non-gRPC must not count as gRPC.
    mixed_ct = validate_h2_request_headers(
        [
            (b":method", b"POST"),
            (b":scheme", b"https"),
            (b":authority", b"cache.internal.example.com:444"),
            (b":path", b"/pkg.Svc/Call"),
            (b"content-type", b"application/grpc"),
            (b"content-type", b"text/plain"),
        ],
        connect_host="cache.internal.example.com",
        connect_port=444,
    )
    assert mixed_ct.is_grpc is False

    # Spaces or non-token chars in :method or spaces in :path must be rejected so
    # HTTP/1.1 fallback cannot splice extra tokens into the upstream request line.
    for bad_method, bad_path in (
        (b"GET /admin HTTP/1.1 X", b"/allowed"),
        (b"GET/POST", b"/allowed"),
        (b"GET", b"/allowed HTTP/1.1"),
    ):
        with pytest.raises(H2RequestRejected):
            validate_h2_request_headers(
                [
                    (b":method", bad_method),
                    (b":scheme", b"https"),
                    (b":authority", b"cache.internal.example.com:444"),
                    (b":path", bad_path),
                ],
                connect_host="cache.internal.example.com",
                connect_port=444,
            )

    # Regular header names/values containing CRLF, NUL, or non-token bytes are rejected
    # independently of h2's receiver defaults before any HTTP/1.1 serialization.
    for bad_hdr in (
        (b"x-bad name", b"ok"),
        (b"x-crlf", b"val\r\nX-Injected: 1"),
        (b"x-nul", b"val\x00rest"),
    ):
        with pytest.raises(H2RequestRejected, match="malformed HTTP/2 header name or value"):
            validate_h2_request_headers(
                [
                    (b":method", b"GET"),
                    (b":scheme", b"https"),
                    (b":authority", b"cache.internal.example.com:444"),
                    (b":path", b"/allowed"),
                    bad_hdr,
                ],
                connect_host="cache.internal.example.com",
                connect_port=444,
            )

    with pytest.raises(ValueError, match="forbidden delimiter"):
        parse_h2_authority("user@cache.internal.example.com:444")

    grpc_headers, grpc_body = build_h2_error_response(403, "denied by policy", is_grpc=True)
    hdr_map = dict(grpc_headers)
    assert grpc_body is None
    assert hdr_map[b":status"] == b"403"
    assert hdr_map[b"content-type"] == b"application/grpc"
    assert hdr_map[b"grpc-status"] == b"7"
    assert b"denied" in hdr_map[b"grpc-message"]


@pytest.mark.parametrize(
    "headers,expected_match,expect_grpc",
    [
        (
            [
                (b":method", b"POST"),
                (b":scheme", b"https"),
                (b":authority", b"other.example.com:444"),
                (b":path", b"/pkg.Svc/Call"),
                (b"content-type", b"application/grpc"),
            ],
            "does not match CONNECT target",
            True,
        ),
        (
            [
                (b":method", b"POST"),
                (b":scheme", b"https"),
                (b":authority", b"cache.internal.example.com:443"),
                (b":path", b"/pkg.Svc/Call"),
            ],
            "does not match CONNECT port",
            False,
        ),
        (
            [
                (b":method", b"POST"),
                (b":method", b"GET"),
                (b":scheme", b"https"),
                (b":authority", b"cache.internal.example.com:444"),
                (b":path", b"/pkg.Svc/Call"),
            ],
            "duplicate pseudo-header",
            False,
        ),
        (
            [
                (b":scheme", b"https"),
                (b":authority", b"cache.internal.example.com:444"),
            ],
            "missing required :method or :path",
            False,
        ),
        (
            [
                (b":method", b"POST"),
                (b":scheme", b"https"),
                (b":authority", b"cache.internal.example.com:444"),
                (b":path", b"https://evil.example.com/pkg.Svc/Call"),
            ],
            "invalid HTTP/2 :path",
            False,
        ),
        (
            [
                (b":method", b"POST"),
                (b":scheme", b"https"),
                (b":path", b"/pkg.Svc/Call"),
                (b"host", b"cache.internal.example.com:444"),
                (b"host", b"cache.internal.example.com:444"),
            ],
            "multiple host headers",
            False,
        ),
        (
            [(b":method", b"POST"), (b":scheme", b"https"), (b":path", b"/pkg.Svc/Call")],
            "missing :authority header",
            False,
        ),
        (
            [
                (b":method", b"POST"),
                (b":scheme", b"http"),
                (b":authority", b"cache.internal.example.com:444"),
                (b":path", b"/pkg.Svc/Call"),
            ],
            "unsupported HTTP/2 :scheme",
            False,
        ),
        (
            [
                (b":method", b"POST"),
                (b":scheme", b"https"),
                (b":authority", b"cache.internal.example.com:444"),
                (b"host", b"other.example.com:444"),
                (b":path", b"/pkg.Svc/Call"),
            ],
            "host header .* does not match CONNECT target",
            False,
        ),
    ],
)
def test_h2_header_validation_rejects_malformed_and_mismatched_inputs(
    headers: list[tuple[bytes, bytes]],
    expected_match: str,
    expect_grpc: bool,
) -> None:
    with pytest.raises(H2RequestRejected, match=expected_match) as excinfo:
        validate_h2_request_headers(
            headers,
            connect_host="cache.internal.example.com",
            connect_port=444,
        )
    assert excinfo.value.is_grpc is expect_grpc


# ------------------------------------------------------------------
# 4. Scoped private-CIDR allowlisting, multi-record DNS & bad ports
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_proxy_scoped_allowed_cidrs_enforces_per_target_and_blocks_imds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ca_cert, ca_key = ensure_ca(cache_dir=tmp_path / "proxy-ca")
    client_ca, client_ca_key, _ = generate_mtls_ca(tmp_path / "mtls-ca")
    cert_path, key_path = issue_mtls_leaf(
        tmp_path / "mtls-ca", client_ca, client_ca_key, common_name="client", client_auth=True
    )
    combined = write_combined_pem(cert_path, key_path, tmp_path / "combined.pem")
    provider = MtlsContextProvider(str(combined))
    proxy = EgressProxy(
        parse_rules(
            [
                "POST cache.internal.example.com:444/**",
                "GET other.internal.example.com/**",
            ]
        ),
        ca_cert,
        ca_key,
        block_private_destinations=True,
        mtls_identities=[
            MtlsIdentityRule(
                host="cache.internal.example.com",
                port=444,
                context_provider=provider,
                allowed_cidrs=("10.0.0.0/8",),
            )
        ],
    )

    loop = asyncio.get_running_loop()

    monkeypatch.setattr(loop, "getaddrinfo", resolve_to_ips(["10.20.30.40"]))
    assert (
        await proxy._assert_destination_allowed("cache.internal.example.com", 444) == "10.20.30.40"
    )

    # Same host on a different port and another host must not inherit 10.0.0.0/8.
    with pytest.raises(PermissionError):
        await proxy._assert_destination_allowed("cache.internal.example.com", 443)
    with pytest.raises(PermissionError):
        await proxy._assert_destination_allowed("other.internal.example.com", 444)

    for denied_ips in (
        ["172.16.0.1"],
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["168.63.129.16"],
        ["100.100.100.200"],
        ["fd00:ec2::254"],
        ["fe80::1%eth0"],
        # Mixed allowed + blocked multi-record DNS must still fail closed.
        ["10.20.30.40", "169.254.169.254"],
        ["10.20.30.40", "127.0.0.1"],
    ):
        monkeypatch.setattr(loop, "getaddrinfo", resolve_to_ips(denied_ips))
        with pytest.raises(PermissionError):
            await proxy._assert_destination_allowed("cache.internal.example.com", 444)

    # Malformed CONNECT ports, including int()-accepted forms like +444 and 4_44, fail 403.
    proxy_port = await proxy.start_tcp()
    try:
        for bad_target in (
            "cache.internal.example.com:0",
            "cache.internal.example.com:65536",
            "cache.internal.example.com:+444",
            "cache.internal.example.com:4_44",
        ):
            resp = await asyncio.to_thread(
                _plain_http_proxy_request,
                proxy_port,
                f"CONNECT {bad_target} HTTP/1.1\r\nHost: {bad_target}\r\n\r\n".encode(),
            )
            assert b"403 Forbidden" in resp, bad_target
    finally:
        await proxy.stop()


# ------------------------------------------------------------------
# 5. Live mTLS HTTP/1.1: enforcement, no replay, rotation, fail-closed
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_proxy_mtls_http1_enforces_rules_prevents_replay_and_rotates_certs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy_ca_cert, proxy_ca_key = ensure_ca(cache_dir=tmp_path / "proxy-ca")
    proxy_bundle = ensure_ca_bundle(proxy_ca_cert, cache_dir=tmp_path / "proxy-ca")

    mtls_dir = tmp_path / "mtls"
    upstream_ca, upstream_ca_key, upstream_ca_path = generate_mtls_ca(mtls_dir, "upstream-ca")
    host = "api.internal.example.com"
    other_host = "other.internal.example.com"
    srv_cert, srv_key = issue_mtls_leaf(
        mtls_dir,
        upstream_ca,
        upstream_ca_key,
        common_name=host,
        dns_names=(host, other_host),
        client_auth=False,
        prefix="server",
    )
    client_v1_cert, client_v1_key = issue_mtls_leaf(
        mtls_dir,
        upstream_ca,
        upstream_ca_key,
        common_name="client-v1",
        client_auth=True,
        prefix="c1",
    )
    client_v2_cert, client_v2_key = issue_mtls_leaf(
        mtls_dir,
        upstream_ca,
        upstream_ca_key,
        common_name="client-v2",
        client_auth=True,
        prefix="c2",
    )

    active_cert = mtls_dir / "active.crt"
    active_key = mtls_dir / "active.key"
    active_cert.write_bytes(client_v1_cert.read_bytes())
    active_key.write_bytes(client_v1_key.read_bytes())

    seen_client_cns: list[str | None] = []

    def _make_server_ctx(*, require_client_cert: bool) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile=str(srv_cert), keyfile=str(srv_key))
        ctx.load_verify_locations(cafile=str(upstream_ca_path))
        ctx.verify_mode = ssl.CERT_REQUIRED if require_client_cert else ssl.CERT_OPTIONAL
        return ctx

    async def _mtls_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        cn = peer_common_name(writer.get_extra_info("peercert"))
        seen_client_cns.append(cn)
        await reader.readuntil(b"\r\n\r\n")
        body = (cn or "no-cert").encode()
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()

    mtls_server = await asyncio.start_server(
        _mtls_handler, "127.0.0.1", 0, ssl=_make_server_ctx(require_client_cert=True)
    )
    mtls_port = mtls_server.sockets[0].getsockname()[1]

    optional_server = await asyncio.start_server(
        _mtls_handler, "127.0.0.1", 0, ssl=_make_server_ctx(require_client_cert=False)
    )
    optional_port = optional_server.sockets[0].getsockname()[1]

    provider = MtlsContextProvider(
        str(active_cert), key_file=str(active_key), ca_file=str(upstream_ca_path)
    )
    proxy = EgressProxy(
        parse_rules(
            [
                f"GET {host}:{mtls_port}/api/v1/**",
                f"GET {host}:{optional_port}/api/v1/**",
                f"GET {other_host}:{optional_port}/api/v1/**",
            ]
        ),
        proxy_ca_cert,
        proxy_ca_key,
        upstream_ca_bundle=upstream_ca_path,
        block_private_destinations=False,
        mtls_identities=[MtlsIdentityRule(host=host, port=mtls_port, context_provider=provider)],
    )
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve_to_ips(["127.0.0.1"]))

    try:
        resp1 = await asyncio.to_thread(
            _https_connect_request,
            proxy_port,
            f"{host}:{mtls_port}",
            host,
            proxy_bundle,
            f"GET /api/v1/ok HTTP/1.1\r\nHost: {host}:{mtls_port}\r\n\r\n".encode(),
        )
        assert b"200 OK" in resp1 and resp1.endswith(b"client-v1")

        # Disallowed path is rejected with 403 without dialing upstream.
        count_before = len(seen_client_cns)
        resp_denied = await asyncio.to_thread(
            _https_connect_request,
            proxy_port,
            f"{host}:{mtls_port}",
            host,
            proxy_bundle,
            f"GET /admin/secret HTTP/1.1\r\nHost: {host}:{mtls_port}\r\n\r\n".encode(),
        )
        assert b"403 Forbidden" in resp_denied
        assert len(seen_client_cns) == count_before

        # Inner Host header mismatch and absolute-form targets in CONNECT fail with 403.
        bad_host_req = (
            f"GET /api/v1/ok HTTP/1.1\r\nHost: admin.internal.example.com:{mtls_port}\r\n\r\n"
        ).encode()
        resp_bad_host = await asyncio.to_thread(
            _https_connect_request,
            proxy_port,
            f"{host}:{mtls_port}",
            host,
            proxy_bundle,
            bad_host_req,
        )
        assert b"403 Forbidden" in resp_bad_host
        abs_target_req = (
            f"GET https://admin.internal.example.com/api/v1/ok HTTP/1.1\r\n"
            f"Host: {host}:{mtls_port}\r\n\r\n"
        ).encode()
        resp_abs_target = await asyncio.to_thread(
            _https_connect_request,
            proxy_port,
            f"{host}:{mtls_port}",
            host,
            proxy_bundle,
            abs_target_req,
        )
        assert b"403 Forbidden" in resp_abs_target
        assert len(seen_client_cns) == count_before

        # Plaintext HTTP to an mTLS-bound target must be rejected with 403.
        resp_plain = await asyncio.to_thread(
            _plain_http_proxy_request,
            proxy_port,
            (
                f"GET http://{host}:{mtls_port}/api/v1/ok HTTP/1.1\r\n"
                f"Host: {host}:{mtls_port}\r\nConnection: close\r\n\r\n"
            ).encode(),
        )
        assert b"403 Forbidden" in resp_plain
        assert len(seen_client_cns) == count_before

        # Different port on same host and different host never receive the client cert.
        resp_other_port = await asyncio.to_thread(
            _https_connect_request,
            proxy_port,
            f"{host}:{optional_port}",
            host,
            proxy_bundle,
            f"GET /api/v1/check HTTP/1.1\r\nHost: {host}:{optional_port}\r\n\r\n".encode(),
        )
        assert b"200 OK" in resp_other_port and resp_other_port.endswith(b"no-cert")

        resp_other_host = await asyncio.to_thread(
            _https_connect_request,
            proxy_port,
            f"{other_host}:{optional_port}",
            other_host,
            proxy_bundle,
            f"GET /api/v1/check HTTP/1.1\r\nHost: {other_host}:{optional_port}\r\n\r\n".encode(),
        )
        assert b"200 OK" in resp_other_host and resp_other_host.endswith(b"no-cert")

        # Atomic cert rotation on disk takes effect on the next connection.
        new_cert = mtls_dir / "active.crt.tmp"
        new_key = mtls_dir / "active.key.tmp"
        new_cert.write_bytes(client_v2_cert.read_bytes())
        new_key.write_bytes(client_v2_key.read_bytes())
        new_cert.replace(active_cert)
        new_key.replace(active_key)

        resp2 = await asyncio.to_thread(
            _https_connect_request,
            proxy_port,
            f"{host}:{mtls_port}",
            host,
            proxy_bundle,
            f"GET /api/v1/after-rotate HTTP/1.1\r\nHost: {host}:{mtls_port}\r\n\r\n".encode(),
        )
        assert b"200 OK" in resp2 and resp2.endswith(b"client-v2")

        # Corrupting the cert fails closed with 502 and never dials upstream unauthenticated.
        count_before_corrupt = len(seen_client_cns)
        active_cert.write_text("corrupt", encoding="utf-8")
        resp_corrupt = await asyncio.to_thread(
            _https_connect_request,
            proxy_port,
            f"{host}:{mtls_port}",
            host,
            proxy_bundle,
            f"GET /api/v1/corrupt HTTP/1.1\r\nHost: {host}:{mtls_port}\r\n\r\n".encode(),
        )
        assert b"502 Bad Gateway" in resp_corrupt
        assert len(seen_client_cns) == count_before_corrupt
    finally:
        await proxy.stop()
        mtls_server.close()
        optional_server.close()
        await mtls_server.wait_closed()
        await optional_server.wait_closed()


# ------------------------------------------------------------------
# 6. Live mTLS HTTP/2 & gRPC MITM: rules, flow control, trailers, errors
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_proxy_mtls_grpc_http2_allow_deny_authority_and_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy_ca_cert, proxy_ca_key = ensure_ca(cache_dir=tmp_path / "proxy-ca")
    proxy_bundle = ensure_ca_bundle(proxy_ca_cert, cache_dir=tmp_path / "proxy-ca")

    mtls_dir = tmp_path / "mtls-h2"
    upstream_ca, upstream_ca_key, upstream_ca_path = generate_mtls_ca(mtls_dir, "grpc-ca")
    host = "cache.internal.example.com"
    srv_cert, srv_key = issue_mtls_leaf(
        mtls_dir,
        upstream_ca,
        upstream_ca_key,
        common_name=host,
        dns_names=(host,),
        client_auth=False,
        prefix="grpc-srv",
    )
    c1_cert, c1_key = issue_mtls_leaf(
        mtls_dir,
        upstream_ca,
        upstream_ca_key,
        common_name="grpc-client-v1",
        client_auth=True,
        prefix="gc1",
    )
    c2_cert, c2_key = issue_mtls_leaf(
        mtls_dir,
        upstream_ca,
        upstream_ca_key,
        common_name="grpc-client-v2",
        client_auth=True,
        prefix="gc2",
    )

    active_cert = mtls_dir / "client.crt"
    active_key = mtls_dir / "client.key"
    active_cert.write_bytes(c1_cert.read_bytes())
    active_key.write_bytes(c1_key.read_bytes())

    upstream_accepts = 0
    upstream_calls: list[tuple[str, str | None, dict[str, str]]] = []
    # 192 KiB exceeds HTTP/2's 65535-byte default window to force WindowUpdated resumption.
    large_payload = b"x" * (192 * 1024)

    async def _grpc_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal upstream_accepts
        upstream_accepts += 1
        cn = peer_common_name(writer.get_extra_info("peercert"))
        srv = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        srv.initiate_connection()
        writer.write(srv.data_to_send())
        await writer.drain()
        req_paths: dict[int, str] = {}
        req_bodies: dict[int, bytearray] = {}
        req_trailers: dict[int, dict[str, str]] = {}
        pending_out: dict[int, tuple[bytearray, list[tuple[str, str]]]] = {}

        def _pump_out(stream_id: int) -> None:
            item = pending_out.get(stream_id)
            if item is None:
                return
            buf, trailers = item
            while buf:
                win = srv.local_flow_control_window(stream_id)
                if win <= 0:
                    return
                n = min(len(buf), win, srv.max_outbound_frame_size)
                srv.send_data(stream_id, bytes(buf[:n]), end_stream=False)
                del buf[:n]
            srv.send_headers(stream_id, trailers, end_stream=True)
            pending_out.pop(stream_id, None)

        try:
            while data := await reader.read(65536):
                for event in srv.receive_data(data):
                    if isinstance(event, h2.events.RequestReceived):
                        req_paths[event.stream_id] = dict(event.headers)[":path"]
                        req_bodies[event.stream_id] = bytearray()
                        req_trailers[event.stream_id] = {}
                    elif isinstance(event, h2.events.DataReceived):
                        req_bodies.setdefault(event.stream_id, bytearray()).extend(event.data)
                        if event.flow_controlled_length > 0:
                            srv.acknowledge_received_data(
                                event.flow_controlled_length, event.stream_id
                            )
                        # Bidirectional streaming: reply with an initial response chunk
                        # before the client sends END_STREAM so full-request buffering fails.
                        if (
                            req_paths.get(event.stream_id) == "/pkg.Svc/AllowedBidi"
                            and event.data == b"ping-1"
                        ):
                            srv.send_headers(
                                event.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            srv.send_data(event.stream_id, b"pong-1;", end_stream=False)
                    elif isinstance(event, h2.events.TrailersReceived):
                        req_trailers[event.stream_id] = dict(event.headers)
                    elif isinstance(event, h2.events.WindowUpdated):
                        if event.stream_id == 0:
                            for sid in list(pending_out):
                                _pump_out(sid)
                        else:
                            _pump_out(event.stream_id)
                    elif isinstance(event, h2.events.StreamEnded):
                        path = req_paths.pop(event.stream_id, "")
                        body = bytes(req_bodies.pop(event.stream_id, bytearray()))
                        trailers = req_trailers.pop(event.stream_id, {})
                        upstream_calls.append((path, cn, trailers))
                        if path == "/pkg.Svc/AllowedBidi":
                            srv.send_data(event.stream_id, b"pong-2:" + body, end_stream=False)
                            srv.send_headers(
                                event.stream_id,
                                [("grpc-status", "0"), ("grpc-message", "bidi-ok")],
                                end_stream=True,
                            )
                        elif path == "/pkg.Svc/AllowedTrailersOnly":
                            srv.send_headers(
                                event.stream_id,
                                [
                                    (":status", "200"),
                                    ("content-type", "application/grpc"),
                                    ("grpc-status", "5"),
                                    ("grpc-message", "not found"),
                                ],
                                end_stream=True,
                            )
                        elif path == "/pkg.Svc/AllowedLarge":
                            srv.send_headers(
                                event.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            pending_out[event.stream_id] = (
                                bytearray(body),
                                [("grpc-status", "0"), ("grpc-message", "large-ok")],
                            )
                            _pump_out(event.stream_id)
                        else:
                            srv.send_headers(
                                event.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            srv.send_data(
                                event.stream_id, f"chunk1:{cn};".encode(), end_stream=False
                            )
                            srv.send_data(event.stream_id, b"chunk2:done", end_stream=False)
                            srv.send_headers(
                                event.stream_id,
                                [("grpc-status", "0"), ("grpc-message", "ok")],
                                end_stream=True,
                            )
                out = srv.data_to_send()
                if out:
                    writer.write(out)
                    await writer.drain()
        finally:
            writer.close()

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    server_ctx.load_cert_chain(certfile=str(srv_cert), keyfile=str(srv_key))
    server_ctx.load_verify_locations(cafile=str(upstream_ca_path))
    server_ctx.verify_mode = ssl.CERT_REQUIRED
    server_ctx.set_alpn_protocols(["h2"])

    upstream = await asyncio.start_server(_grpc_upstream, "127.0.0.1", 0, ssl=server_ctx)
    upstream_port = upstream.sockets[0].getsockname()[1]

    provider = MtlsContextProvider(
        str(active_cert), key_file=str(active_key), ca_file=str(upstream_ca_path)
    )
    proxy = EgressProxy(
        parse_rules([{"grpc": f"{host}:{upstream_port}", "methods": ["pkg.Svc/Allowed*"]}]),
        proxy_ca_cert,
        proxy_ca_key,
        block_private_destinations=False,
        mtls_identities=[
            MtlsIdentityRule(host=host, port=upstream_port, context_provider=provider)
        ],
    )
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve_to_ips(["127.0.0.1"]))

    def _call(
        authority: str,
        path: str,
        *,
        content_type: str = "application/grpc",
        body: bytes = b"\x00\x00\x00\x00\x02hi",
        trailers: list[tuple[str, str]] | None = None,
    ) -> tuple[dict[str, str], bytes, dict[str, str]]:
        return h2_client_exchange(
            proxy_port,
            f"{host}:{upstream_port}",
            host,
            proxy_bundle,
            [
                (":method", "POST"),
                (":scheme", "https"),
                (":authority", authority),
                (":path", path),
                ("content-type", content_type),
            ],
            request_body=body,
            request_trailers=trailers,
        )

    try:
        # Disallowed gRPC method returns 403 + grpc-status: 7 without dialing upstream.
        h_deny, _, _ = await asyncio.to_thread(_call, f"{host}:{upstream_port}", "/pkg.Svc/Denied")
        assert h_deny[":status"] == "403"
        assert h_deny["grpc-status"] == "7"
        assert upstream_calls == []

        # Non-gRPC HTTP/2 POST to the allowed path is rejected by the gRPC rule.
        h_nongrpc, _, _ = await asyncio.to_thread(
            lambda: _call(
                f"{host}:{upstream_port}", "/pkg.Svc/Allowed", content_type="application/json"
            )
        )
        assert h_nongrpc[":status"] == "403"
        assert "grpc-status" not in h_nongrpc
        assert upstream_calls == []

        # Mismatched :authority returns 403 + grpc-status: 7 without dialing upstream.
        h_auth, _, _ = await asyncio.to_thread(
            _call, f"evil.example.com:{upstream_port}", "/pkg.Svc/Allowed"
        )
        assert h_auth[":status"] == "403"
        assert h_auth["grpc-status"] == "7"
        assert upstream_calls == []
        # Confirm denied streams never even opened an upstream TCP/TLS connection.
        assert upstream_accepts == 0

        # True bidirectional streaming: client waits for upstream pong-1 before sending ping-2.
        h_bidi, body_bidi, tr_bidi = await asyncio.to_thread(
            lambda: h2_client_exchange(
                proxy_port,
                f"{host}:{upstream_port}",
                host,
                proxy_bundle,
                [
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{upstream_port}"),
                    (":path", "/pkg.Svc/AllowedBidi"),
                    ("content-type", "application/grpc"),
                ],
                request_body=b"ping-1",
                second_body_after_first_response=b"ping-2",
            )
        )
        assert h_bidi[":status"] == "200"
        assert body_bidi == b"pong-1;pong-2:ping-1ping-2"
        assert tr_bidi["grpc-status"] == "0"

        # Allowed gRPC method streams response + grpc-status: 0 and forwards request trailers.
        h_ok, body_ok, tr_ok = await asyncio.to_thread(
            lambda: _call(
                f"{host}:{upstream_port}",
                "/pkg.Svc/Allowed",
                trailers=[("x-req-trailer", "done")],
            )
        )
        assert h_ok[":status"] == "200"
        assert body_ok == b"chunk1:grpc-client-v1;chunk2:done"
        assert tr_ok["grpc-status"] == "0"
        assert upstream_calls[-1] == (
            "/pkg.Svc/Allowed",
            "grpc-client-v1",
            {"x-req-trailer": "done"},
        )

        # Trailers-only gRPC response (single HEADERS with END_STREAM) is preserved.
        h_to, body_to, _ = await asyncio.to_thread(
            _call, f"{host}:{upstream_port}", "/pkg.Svc/AllowedTrailersOnly"
        )
        assert h_to[":status"] == "200"
        assert h_to["grpc-status"] == "5"
        assert body_to == b""

        # Large bidirectional payload (>65535 B) exercises HTTP/2 flow-control resumption.
        h_big, body_big, tr_big = await asyncio.to_thread(
            lambda: _call(f"{host}:{upstream_port}", "/pkg.Svc/AllowedLarge", body=large_payload)
        )
        assert h_big[":status"] == "200"
        assert body_big == large_payload
        assert tr_big["grpc-status"] == "0"

        # Mixed allowed + denied streams on one persistent HTTP/2 connection.
        multi_results = await asyncio.to_thread(
            h2_client_multi_stream_exchange,
            proxy_port,
            f"{host}:{upstream_port}",
            host,
            proxy_bundle,
            [
                (
                    [
                        (":method", "POST"),
                        (":scheme", "https"),
                        (":authority", f"{host}:{upstream_port}"),
                        (":path", "/pkg.Svc/Denied"),
                        ("content-type", "application/grpc"),
                    ],
                    b"\x00\x00\x00\x00\x02hi",
                ),
                (
                    [
                        (":method", "POST"),
                        (":scheme", "https"),
                        (":authority", f"{host}:{upstream_port}"),
                        (":path", "/pkg.Svc/Allowed"),
                        ("content-type", "application/grpc"),
                    ],
                    b"\x00\x00\x00\x00\x02hi",
                ),
            ],
        )
        assert multi_results[0][0][":status"] == "403"
        assert multi_results[0][0]["grpc-status"] == "7"
        assert multi_results[1][0][":status"] == "200"
        assert multi_results[1][1] == b"chunk1:grpc-client-v1;chunk2:done"
        assert multi_results[1][2]["grpc-status"] == "0"

        # Cert rotation on disk is picked up on subsequent HTTP/2 connections.
        tmp_c = mtls_dir / "client.crt.new"
        tmp_k = mtls_dir / "client.key.new"
        tmp_c.write_bytes(c2_cert.read_bytes())
        tmp_k.write_bytes(c2_key.read_bytes())
        tmp_c.replace(active_cert)
        tmp_k.replace(active_key)

        h_ok2, body_ok2, tr_ok2 = await asyncio.to_thread(
            _call, f"{host}:{upstream_port}", "/pkg.Svc/Allowed"
        )
        assert h_ok2[":status"] == "200"
        assert body_ok2 == b"chunk1:grpc-client-v2;chunk2:done"
        assert tr_ok2["grpc-status"] == "0"
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


@pytest.mark.asyncio
async def test_proxy_h2_upstream_dial_errors_and_goaway_and_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy_ca_cert, proxy_ca_key = ensure_ca(cache_dir=tmp_path / "proxy-ca")
    proxy_bundle = ensure_ca_bundle(proxy_ca_cert, cache_dir=tmp_path / "proxy-ca")
    host = "grpc-err.internal.example.com"

    # 1. Upstream dial failure (connection refused on closed port) maps to 502 + grpc-status: 14.
    dead_port = unused_tcp_port()

    proxy = EgressProxy(
        parse_rules([{"grpc": f"{host}:{dead_port}", "methods": ["pkg.Svc/*"]}]),
        proxy_ca_cert,
        proxy_ca_key,
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve_to_ips(["127.0.0.1"]))
    try:
        hdrs, _, _ = await asyncio.to_thread(
            h2_client_exchange,
            proxy_port,
            f"{host}:{dead_port}",
            host,
            proxy_bundle,
            [
                (":method", "POST"),
                (":scheme", "https"),
                (":authority", f"{host}:{dead_port}"),
                (":path", "/pkg.Svc/Call"),
                ("content-type", "application/grpc"),
            ],
        )
        assert hdrs[":status"] == "502"
        assert hdrs["grpc-status"] == "14"
    finally:
        await proxy.stop()

    # 2. DNS rebinding between CONNECT and H2 upstream dial returns 403 + grpc-status: 7.
    rebind_calls = 0

    async def _rebind_getaddrinfo(
        h: str, p: int, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ):
        nonlocal rebind_calls
        del h, family, type, proto, flags
        rebind_calls += 1
        ip = "93.184.216.34" if rebind_calls == 1 else "169.254.169.254"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, p))]

    proxy_rebind = EgressProxy(
        parse_rules([{"grpc": f"{host}:{dead_port}", "methods": ["pkg.Svc/*"]}]),
        proxy_ca_cert,
        proxy_ca_key,
        block_private_destinations=True,
    )
    rebind_port = await proxy_rebind.start_tcp()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _rebind_getaddrinfo)
    try:
        hdrs, _, _ = await asyncio.to_thread(
            h2_client_exchange,
            rebind_port,
            f"{host}:{dead_port}",
            host,
            proxy_bundle,
            [
                (":method", "POST"),
                (":scheme", "https"),
                (":authority", f"{host}:{dead_port}"),
                (":path", "/pkg.Svc/Call"),
                ("content-type", "application/grpc"),
            ],
        )
        assert hdrs[":status"] == "403"
        assert hdrs["grpc-status"] == "7"
    finally:
        await proxy_rebind.stop()

    # 3. Upstream RST_STREAM propagates and graceful GOAWAY(NO_ERROR) drains accepted RPCs.
    up_ca, up_ca_key, up_ca_path = generate_mtls_ca(tmp_path / "goaway-ca", "goaway-ca")
    srv_cert, srv_key = issue_mtls_leaf(
        tmp_path / "goaway-ca",
        up_ca,
        up_ca_key,
        common_name=host,
        dns_names=(host,),
        client_auth=False,
    )
    reset_seen = asyncio.Event()
    goaway_seen = asyncio.Event()
    goaway_upstream_conns = 0
    buffered_upstream_closed = threading.Event()
    delayed_goaway_sent = threading.Event()
    delayed_goaway_eof = asyncio.Event()
    buffered_payload = b"D" * (16 * 1024)

    async def _goaway_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal goaway_upstream_conns
        goaway_upstream_conns += 1
        conn_num = goaway_upstream_conns
        srv = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        srv.initiate_connection()
        writer.write(srv.data_to_send())
        await writer.drain()
        signal_closed = False
        try:
            while data := await reader.read(65536):
                done_conn = False
                for event in srv.receive_data(data):
                    if isinstance(event, h2.events.RequestReceived):
                        path = dict(event.headers)[":path"]
                        if path == "/pkg.Svc/Reset":
                            srv.reset_stream(
                                event.stream_id, error_code=h2.errors.ErrorCodes.CANCEL
                            )
                            reset_seen.set()
                            done_conn = True
                        elif path == "/pkg.Svc/GoAwayGraceful":
                            # Emit wire GOAWAY(NO_ERROR) advertising this stream as accepted
                            # (like grpc-go/Netty), then finish delivering its gRPC response.
                            import hyperframe.frame

                            goaway_frame = hyperframe.frame.GoAwayFrame(
                                0, last_stream_id=event.stream_id, error_code=0
                            ).serialize()
                            writer.write(goaway_frame)
                            await writer.drain()
                            await asyncio.sleep(0.02)
                            srv.send_headers(
                                event.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            srv.send_data(
                                event.stream_id,
                                f"drained-ok:{conn_num}".encode(),
                                end_stream=False,
                            )
                            srv.send_headers(
                                event.stream_id,
                                [("grpc-status", "0"), ("grpc-message", "ok")],
                                end_stream=True,
                            )
                            goaway_seen.set()
                            done_conn = True
                        elif path == "/pkg.Svc/AfterGoAway":
                            srv.send_headers(
                                event.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            srv.send_data(
                                event.stream_id,
                                f"replaced-ok:{conn_num}".encode(),
                                end_stream=False,
                            )
                            srv.send_headers(
                                event.stream_id,
                                [("grpc-status", "0"), ("grpc-message", "replaced")],
                                end_stream=True,
                            )
                            done_conn = True
                        elif path == "/pkg.Svc/GoAwayClosedWhileBuffered":
                            # Complete response + trailers, then send GOAWAY(NO_ERROR) and
                            # immediately close TCP while client still withholds window credit.
                            import hyperframe.frame

                            srv.send_headers(
                                event.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            srv.send_data(event.stream_id, buffered_payload, end_stream=False)
                            srv.send_headers(
                                event.stream_id,
                                [("grpc-status", "0"), ("grpc-message", "buffered-ok")],
                                end_stream=True,
                            )
                            writer.write(srv.data_to_send())
                            writer.write(
                                hyperframe.frame.GoAwayFrame(
                                    0, last_stream_id=event.stream_id, error_code=0
                                ).serialize()
                            )
                            await writer.drain()
                            signal_closed = True
                            done_conn = True
                        elif path == "/pkg.Svc/GoAwayKeepOpenWhileBuffered":
                            # Send GOAWAY(NO_ERROR) + complete response + trailers while
                            # client withholds credit, then leave TCP open without further
                            # frames; once client reopens credit, the proxy must close us.
                            import hyperframe.frame

                            writer.write(
                                hyperframe.frame.GoAwayFrame(
                                    0, last_stream_id=event.stream_id, error_code=0
                                ).serialize()
                            )
                            srv.send_headers(
                                event.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            srv.send_data(event.stream_id, buffered_payload, end_stream=False)
                            srv.send_headers(
                                event.stream_id,
                                [("grpc-status", "0"), ("grpc-message", "keepopen-ok")],
                                end_stream=True,
                            )
                            writer.write(srv.data_to_send())
                            await writer.drain()
                            delayed_goaway_sent.set()
                            # Wait for the proxy to retire and close this draining socket
                            # once downstream credit drains the final stream.
                            while chunk := await asyncio.wait_for(reader.read(65536), timeout=5):
                                srv.receive_data(chunk)
                            delayed_goaway_eof.set()
                            done_conn = True
                out = srv.data_to_send()
                if out:
                    writer.write(out)
                    await writer.drain()
                if done_conn:
                    break
        finally:
            writer.close()
            if signal_closed:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), timeout=2)
                await asyncio.sleep(0.05)
                buffered_upstream_closed.set()

    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    srv_ctx.load_cert_chain(certfile=str(srv_cert), keyfile=str(srv_key))
    srv_ctx.set_alpn_protocols(["h2"])
    goaway_srv = await asyncio.start_server(_goaway_upstream, "127.0.0.1", 0, ssl=srv_ctx)
    goaway_port = goaway_srv.sockets[0].getsockname()[1]

    proxy_goaway = EgressProxy(
        parse_rules([{"grpc": f"{host}:{goaway_port}", "methods": ["pkg.Svc/*"]}]),
        proxy_ca_cert,
        proxy_ca_key,
        upstream_ca_bundle=up_ca_path,
        block_private_destinations=False,
    )
    proxy_goaway_port = await proxy_goaway.start_tcp()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve_to_ips(["127.0.0.1"]))
    try:
        reset_codes: list[int] = []
        hdrs_rst, _, _ = await asyncio.to_thread(
            lambda: h2_client_exchange(
                proxy_goaway_port,
                f"{host}:{goaway_port}",
                host,
                proxy_bundle,
                [
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{goaway_port}"),
                    (":path", "/pkg.Svc/Reset"),
                    ("content-type", "application/grpc"),
                ],
                reset_code_out=reset_codes,
            )
        )
        assert hdrs_rst == {}
        assert reset_seen.is_set()
        assert reset_codes == [int(h2.errors.ErrorCodes.CANCEL)]

        # Graceful GOAWAY(NO_ERROR) drains the accepted stream, and a subsequent RPC on
        # the same downstream H2 connection dials a fresh replacement upstream connection.
        conns_before_ga = goaway_upstream_conns
        seq_results = await asyncio.to_thread(
            lambda: h2_client_multi_stream_exchange(
                proxy_goaway_port,
                f"{host}:{goaway_port}",
                host,
                proxy_bundle,
                [
                    (
                        [
                            (":method", "POST"),
                            (":scheme", "https"),
                            (":authority", f"{host}:{goaway_port}"),
                            (":path", "/pkg.Svc/GoAwayGraceful"),
                            ("content-type", "application/grpc"),
                        ],
                        b"",
                    ),
                    (
                        [
                            (":method", "POST"),
                            (":scheme", "https"),
                            (":authority", f"{host}:{goaway_port}"),
                            (":path", "/pkg.Svc/AfterGoAway"),
                            ("content-type", "application/grpc"),
                        ],
                        b"",
                    ),
                ],
                sequential=True,
            )
        )
        assert goaway_seen.is_set()
        (hdrs_ga, body_ga, trailers_ga), (hdrs_rep, body_rep, trailers_rep) = seq_results
        assert hdrs_ga[":status"] == "200"
        assert body_ga == f"drained-ok:{conns_before_ga + 1}".encode()
        assert trailers_ga["grpc-status"] == "0"
        assert hdrs_rep[":status"] == "200"
        assert body_rep == f"replaced-ok:{conns_before_ga + 2}".encode()
        assert trailers_rep["grpc-status"] == "0"

        # Upstream finishes response + trailers, sends GOAWAY, and closes TCP while the
        # client withholds window credit; reopening the window must drain data + trailers.
        buf_resets: list[int] = []
        hdrs_buf, body_buf, trailers_buf = await asyncio.to_thread(
            lambda: h2_client_exchange(
                proxy_goaway_port,
                f"{host}:{goaway_port}",
                host,
                proxy_bundle,
                [
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{goaway_port}"),
                    (":path", "/pkg.Svc/GoAwayClosedWhileBuffered"),
                    ("content-type", "application/grpc"),
                ],
                initial_window_size=0,
                wait_before_open_window=lambda: _require_event(buffered_upstream_closed),
                reset_code_out=buf_resets,
            )
        )
        assert buf_resets == []
        assert hdrs_buf[":status"] == "200"
        assert body_buf == buffered_payload
        assert trailers_buf["grpc-status"] == "0"
        assert trailers_buf["grpc-message"] == "buffered-ok"

        # Draining GOAWAY connection that stays open after completing the final stream
        # must be retired and closed promptly once downstream credit finishes draining.
        keepopen_resets: list[int] = []
        hdrs_ko, body_ko, trailers_ko = await asyncio.to_thread(
            lambda: h2_client_exchange(
                proxy_goaway_port,
                f"{host}:{goaway_port}",
                host,
                proxy_bundle,
                [
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{goaway_port}"),
                    (":path", "/pkg.Svc/GoAwayKeepOpenWhileBuffered"),
                    ("content-type", "application/grpc"),
                ],
                initial_window_size=0,
                wait_before_open_window=lambda: _require_event(delayed_goaway_sent),
                reset_code_out=keepopen_resets,
            )
        )
        assert keepopen_resets == []
        assert hdrs_ko[":status"] == "200"
        assert body_ko == buffered_payload
        assert trailers_ko["grpc-status"] == "0"
        assert trailers_ko["grpc-message"] == "keepopen-ok"
        await asyncio.wait_for(delayed_goaway_eof.wait(), timeout=5)
    finally:
        await proxy_goaway.stop()
        goaway_srv.close()
        await goaway_srv.wait_closed()

    # 4. Upstream connection credit recovery: cancelling buffered responses AND upstream
    # RST_STREAM(NO_ERROR) on early-completed responses must both refund upstream
    # connection flow-control credit so a later stream over the SAME upstream connection
    # still receives DATA after >65,535 bytes of buffered responses.
    credit_conns = 0
    cancel_buffered_events = [threading.Event() for _ in range(3)]
    early_rst_buffered_events = [threading.Event() for _ in range(3)]
    cancel_idx = 0
    early_idx = 0
    chunk_24k = b"R" * 24576
    final_chunk = b"F" * 16384

    async def _credit_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal credit_conns, cancel_idx, early_idx
        credit_conns += 1
        srv = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        srv.initiate_connection()
        writer.write(srv.data_to_send())
        await writer.drain()
        pending_out: dict[int, tuple[bytearray, bool, bool]] = {}

        def _pump_out(sid: int) -> None:
            entry = pending_out.get(sid)
            if entry is None:
                return
            buf, send_trailers, send_no_error_rst = entry
            while buf:
                win = srv.local_flow_control_window(sid)
                if win <= 0:
                    return
                n = min(len(buf), win, srv.max_outbound_frame_size)
                piece = bytes(buf[:n])
                del buf[:n]
                end_on_data = not buf and not send_trailers
                srv.send_data(sid, piece, end_stream=end_on_data)
            if send_trailers:
                srv.send_headers(sid, [("grpc-status", "0")], end_stream=True)
            if send_no_error_rst:
                srv.reset_stream(sid, error_code=h2.errors.ErrorCodes.NO_ERROR)
            pending_out.pop(sid, None)

        try:
            while data := await reader.read(65536):
                for ev in srv.receive_data(data):
                    if isinstance(ev, h2.events.RequestReceived):
                        path = dict(ev.headers)[":path"]
                        if path == "/pkg.Svc/CancelBuffered":
                            srv.send_headers(
                                ev.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            pending_out[ev.stream_id] = (bytearray(chunk_24k), False, False)
                            _pump_out(ev.stream_id)
                            out = srv.data_to_send()
                            if out:
                                writer.write(out)
                                await writer.drain()
                            cancel_buffered_events[cancel_idx].set()
                            cancel_idx += 1
                        elif path == "/pkg.Svc/EarlyRstBuffered":
                            srv.send_headers(
                                ev.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            pending_out[ev.stream_id] = (bytearray(chunk_24k), True, True)
                            _pump_out(ev.stream_id)
                            out = srv.data_to_send()
                            if out:
                                writer.write(out)
                                await writer.drain()
                            early_rst_buffered_events[early_idx].set()
                            early_idx += 1
                        elif path == "/pkg.Svc/FinalData":
                            srv.send_headers(
                                ev.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            pending_out[ev.stream_id] = (bytearray(final_chunk), True, False)
                            _pump_out(ev.stream_id)
                    elif isinstance(ev, h2.events.WindowUpdated):
                        if ev.stream_id == 0:
                            for sid in list(pending_out):
                                _pump_out(sid)
                        else:
                            _pump_out(ev.stream_id)
                    elif isinstance(ev, h2.events.StreamReset):
                        pending_out.pop(ev.stream_id, None)
                out = srv.data_to_send()
                if out:
                    writer.write(out)
                    await writer.drain()
        finally:
            writer.close()

    credit_srv = await asyncio.start_server(_credit_upstream, "127.0.0.1", 0, ssl=srv_ctx)
    credit_port = credit_srv.sockets[0].getsockname()[1]
    proxy_credit = EgressProxy(
        parse_rules([{"grpc": f"{host}:{credit_port}", "methods": ["pkg.Svc/*"]}]),
        proxy_ca_cert,
        proxy_ca_key,
        upstream_ca_bundle=up_ca_path,
        block_private_destinations=False,
    )
    proxy_credit_port = await proxy_credit.start_tcp()
    try:
        # Path A: 3 x 24 KiB (=72 KiB > 65,535) cancelled while buffered -> 4th stream succeeds.
        _, final_after_cancel = await asyncio.to_thread(
            lambda: h2_client_response_credit_recovery(
                proxy_credit_port,
                f"{host}:{credit_port}",
                host,
                proxy_bundle,
                buffered_requests=[
                    (
                        [
                            (":method", "POST"),
                            (":scheme", "https"),
                            (":authority", f"{host}:{credit_port}"),
                            (":path", "/pkg.Svc/CancelBuffered"),
                            ("content-type", "application/grpc"),
                        ],
                        True,
                        True,
                    )
                    for _ in range(3)
                ],
                final_headers=[
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{credit_port}"),
                    (":path", "/pkg.Svc/FinalData"),
                    ("content-type", "application/grpc"),
                ],
                wait_stream_buffered=lambda i: _require_event(cancel_buffered_events[i]),
            )
        )
        assert final_after_cancel == final_chunk
        assert credit_conns == 1

        # Path B: 3 x 24 KiB early-completed + RST_STREAM(NO_ERROR) -> all drain + 4th succeeds.
        credit_conns = 0
        drained_early, final_after_early = await asyncio.to_thread(
            lambda: h2_client_response_credit_recovery(
                proxy_credit_port,
                f"{host}:{credit_port}",
                host,
                proxy_bundle,
                buffered_requests=[
                    (
                        [
                            (":method", "POST"),
                            (":scheme", "https"),
                            (":authority", f"{host}:{credit_port}"),
                            (":path", "/pkg.Svc/EarlyRstBuffered"),
                            ("content-type", "application/grpc"),
                        ],
                        False,
                        False,
                    )
                    for _ in range(3)
                ],
                final_headers=[
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{credit_port}"),
                    (":path", "/pkg.Svc/FinalData"),
                    ("content-type", "application/grpc"),
                ],
                wait_stream_buffered=lambda i: _require_event(early_rst_buffered_events[i]),
            )
        )
        assert drained_early == [chunk_24k, chunk_24k, chunk_24k]
        assert final_after_early == final_chunk
        assert credit_conns == 1
    finally:
        await proxy_credit.stop()
        credit_srv.close()
        await credit_srv.wait_closed()


@pytest.mark.asyncio
async def test_proxy_h2_overlapping_allowed_rpcs_respect_upstream_stream_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When an HTTP/2 upstream advertises MAX_CONCURRENT_STREAMS=1, overlapping allowed
    RPCs on one downstream H2 connection spill onto a fresh upstream connection instead
    of failing with 502.
    """
    import h2.settings

    proxy_ca_cert, proxy_ca_key = ensure_ca(cache_dir=tmp_path / "proxy-ca")
    proxy_bundle = ensure_ca_bundle(proxy_ca_cert, cache_dir=tmp_path / "proxy-ca")
    up_ca, up_ca_key, up_ca_path = generate_mtls_ca(tmp_path / "limit-ca", "limit-ca")
    host = "limited.internal.example.com"
    srv_cert, srv_key = issue_mtls_leaf(
        tmp_path / "limit-ca",
        up_ca,
        up_ca_key,
        common_name=host,
        dns_names=(host,),
        client_auth=False,
    )

    upstream_conns = 0
    settings_acked = threading.Event()
    rpc_b_arrived = asyncio.Event()

    async def _max_one_stream_upstream(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal upstream_conns
        upstream_conns += 1
        conn_id = upstream_conns
        srv = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        srv.initiate_connection()
        srv.update_settings({h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: 1})
        writer.write(srv.data_to_send())
        await writer.drain()
        held_sid: int | None = None
        try:
            while data := await reader.read(65536):
                for ev in srv.receive_data(data):
                    if isinstance(ev, h2.events.SettingsAcknowledged):
                        settings_acked.set()
                    elif isinstance(ev, h2.events.RequestReceived):
                        path = dict(ev.headers)[":path"]
                        if path == "/pkg.Svc/RpcA":
                            held_sid = ev.stream_id
                        elif path == "/pkg.Svc/RpcB":
                            rpc_b_arrived.set()
                            srv.send_headers(
                                ev.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            srv.send_data(ev.stream_id, f"B:{conn_id}".encode(), end_stream=False)
                            srv.send_headers(ev.stream_id, [("grpc-status", "0")], end_stream=True)
                out = srv.data_to_send()
                if out:
                    writer.write(out)
                    await writer.drain()
                if held_sid is not None and settings_acked.is_set():
                    # Hold RPC A open until RPC B is admitted on an overflow connection.
                    await asyncio.wait_for(rpc_b_arrived.wait(), timeout=5)
                    srv.send_headers(
                        held_sid,
                        [(":status", "200"), ("content-type", "application/grpc")],
                        end_stream=False,
                    )
                    srv.send_data(held_sid, f"A:{conn_id}".encode(), end_stream=False)
                    srv.send_headers(held_sid, [("grpc-status", "0")], end_stream=True)
                    held_sid = None
                    writer.write(srv.data_to_send())
                    await writer.drain()
        finally:
            writer.close()

    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    srv_ctx.load_cert_chain(certfile=str(srv_cert), keyfile=str(srv_key))
    srv_ctx.set_alpn_protocols(["h2"])
    srv = await asyncio.start_server(_max_one_stream_upstream, "127.0.0.1", 0, ssl=srv_ctx)
    srv_port = srv.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules([{"grpc": f"{host}:{srv_port}", "methods": ["pkg.Svc/*"]}]),
        proxy_ca_cert,
        proxy_ca_key,
        upstream_ca_bundle=up_ca_path,
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve_to_ips(["127.0.0.1"]))
    try:
        results = await asyncio.to_thread(
            lambda: h2_client_multi_stream_exchange(
                proxy_port,
                f"{host}:{srv_port}",
                host,
                proxy_bundle,
                [
                    (
                        [
                            (":method", "POST"),
                            (":scheme", "https"),
                            (":authority", f"{host}:{srv_port}"),
                            (":path", "/pkg.Svc/RpcA"),
                            ("content-type", "application/grpc"),
                        ],
                        b"",
                    ),
                    (
                        [
                            (":method", "POST"),
                            (":scheme", "https"),
                            (":authority", f"{host}:{srv_port}"),
                            (":path", "/pkg.Svc/RpcB"),
                            ("content-type", "application/grpc"),
                        ],
                        b"",
                    ),
                ],
                wait_after_first_request=lambda: _require_event(settings_acked),
            )
        )
        (hdrs_a, body_a, tr_a), (hdrs_b, body_b, tr_b) = results
        assert hdrs_a[":status"] == "200"
        assert body_a == b"A:1"
        assert tr_a["grpc-status"] == "0"
        assert hdrs_b[":status"] == "200"
        assert body_b == b"B:2"
        assert tr_b["grpc-status"] == "0"
        assert upstream_conns == 2
    finally:
        await proxy.stop()
        srv.close()
        await srv.wait_closed()


@pytest.mark.asyncio
async def test_proxy_h2_client_falls_back_to_http1_only_upstream_and_pins_fallback_ca(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dual-protocol clients talking to HTTP/1.1-only TLS upstreams stream incrementally
    (including 1xx informational responses and EOF-delimited bodies), and truncating the
    shared fallback CA bundle after proxy construction does not break mTLS reloads.
    """
    from omnigent.inner.credential_proxy import CredentialRewriteRule

    proxy_ca_cert, proxy_ca_key = ensure_ca(cache_dir=tmp_path / "proxy-ca")
    proxy_bundle = ensure_ca_bundle(proxy_ca_cert, cache_dir=tmp_path / "proxy-ca")

    mtls_dir = tmp_path / "h1-fallback"
    up_ca, up_ca_key, up_ca_path = generate_mtls_ca(mtls_dir, "fallback-ca")
    host = "http1-only.internal.example.com"
    srv_cert, srv_key = issue_mtls_leaf(
        mtls_dir,
        up_ca,
        up_ca_key,
        common_name=host,
        dns_names=(host,),
        client_auth=False,
        prefix="h1-srv",
    )
    c1_cert, c1_key = issue_mtls_leaf(
        mtls_dir, up_ca, up_ca_key, common_name="h1-client-v1", client_auth=True, prefix="h1c1"
    )
    c2_cert, c2_key = issue_mtls_leaf(
        mtls_dir, up_ca, up_ca_key, common_name="h1-client-v2", client_auth=True, prefix="h1c2"
    )
    active_cert = mtls_dir / "active.crt"
    active_key = mtls_dir / "active.key"
    active_cert.write_bytes(c1_cert.read_bytes())
    active_key.write_bytes(c1_key.read_bytes())

    seen_auth: list[str] = []
    loop = asyncio.get_running_loop()
    release_chunked_part2 = asyncio.Event()
    release_eof_part2 = asyncio.Event()

    async def _http1_only_upstream(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        assert writer.get_extra_info("ssl_object").selected_alpn_protocol() in ("http/1.1", None)
        cn = peer_common_name(writer.get_extra_info("peercert")) or "none"
        raw_head = await reader.readuntil(b"\r\n\r\n")
        head_lines = raw_head.decode("latin-1").splitlines()
        req_path = head_lines[0].split(" ", 2)[1]
        req_cl: int | None = None
        req_chunked = False
        for line in head_lines[1:]:
            lower = line.lower()
            if lower.startswith("authorization:"):
                seen_auth.append(line.split(":", 1)[1].strip())
            elif lower.startswith("content-length:"):
                req_cl = int(line.split(":", 1)[1].strip())
            elif lower.startswith("transfer-encoding:") and "chunked" in lower:
                req_chunked = True
        if req_path == "/api/v1/upload-20m":
            assert req_cl is not None
            remaining = req_cl
            received = 0
            while remaining > 0:
                piece = await reader.read(min(remaining, 65536))
                if not piece:
                    break
                received += len(piece)
                remaining -= len(piece)
            body = f"UPLOADED:{received}:{cn}".encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
                + str(len(body)).encode("ascii")
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
        elif req_path == "/api/v1/upload-chunked":
            assert req_chunked
            received = 0
            while True:
                size_line = await reader.readline()
                chunk_size = int(size_line.strip(), 16)
                if chunk_size == 0:
                    await reader.readline()
                    break
                chunk = await reader.readexactly(chunk_size)
                received += len(chunk)
                await reader.readexactly(2)
            body = f"CHUNKED:{received}:{cn}".encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
                + str(len(body)).encode("ascii")
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
        elif req_path == "/api/v1/early-reject":
            # Reply immediately with a final 401 before reading the large upload body,
            # then enable dual ALPN so the next fallback redial on this tunnel hits
            # an upstream that also offers h2.
            nonlocal offer_dual_alpn
            offer_dual_alpn = True
            body = b"EARLY_DENIED"
            writer.write(
                b"HTTP/1.1 401 Unauthorized\r\nContent-Type: text/plain\r\nContent-Length: "
                + str(len(body)).encode("ascii")
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
        elif req_path == "/api/v1/trailers":
            assert req_chunked
            received_chunks = bytearray()
            while True:
                size_line = await reader.readline()
                chunk_size = int(size_line.strip(), 16)
                if chunk_size == 0:
                    break
                received_chunks.extend(await reader.readexactly(chunk_size))
                await reader.readexactly(2)
            req_trailers: dict[str, str] = {}
            while True:
                tline = await reader.readline()
                if not tline or tline in (b"\r\n", b"\n"):
                    break
                k, _, v = tline.decode("latin-1").partition(":")
                req_trailers[k.strip().lower()] = v.strip()
            req_checksum = req_trailers.get("x-upload-checksum", "")
            body = f"BODY:{received_chunks.decode()}|REQ_TR:{req_checksum}".encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                b"Transfer-Encoding: chunked\r\nTrailer: X-Resp-Checksum\r\n"
                b"Connection: close\r\n\r\n"
                + f"{len(body):x}\r\n".encode("ascii")
                + body
                + b"\r\n0\r\nX-Resp-Checksum: sha256=resp456\r\n\r\n"
            )
        elif req_path == "/api/v1/te-header":
            # Misbehaving HTTP/1.1 upstream echoing request-only TE: gzip must have TE
            # stripped rather than failing h2 response-header encoding.
            writer.write(
                b"HTTP/1.1 200 OK\r\nTE: gzip\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
            )
        elif req_path == "/api/v1/bad-h2-header":
            # Response containing an HTTP/2-illegal header name must promptly reset the
            # downstream stream instead of leaving it unanswered until timeout.
            writer.write(
                b"HTTP/1.1 200 OK\r\nBad Header: 1\r\n"
                b"Content-Length: 2\r\nConnection: close\r\n\r\nok"
            )
        elif req_path == "/api/v1/early-hints":
            writer.write(b"HTTP/1.1 103 Early Hints\r\nLink: </style.css>; rel=preload\r\n\r\n")
            await writer.drain()
            body = f"AFTER_103:{cn}".encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
                + str(len(body)).encode("ascii")
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
        elif req_path == "/api/v1/stream-chunked":
            part1 = f"CHUNK1:{cn}|".encode()
            part2 = b"CHUNK2:END"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                + f"{len(part1):x}\r\n".encode("ascii")
                + part1
                + b"\r\n"
            )
            await writer.drain()
            # Block until the client confirms it already received part1 before part2 is sent.
            await asyncio.wait_for(release_chunked_part2.wait(), timeout=10)
            writer.write(f"{len(part2):x}\r\n".encode("ascii") + part2 + b"\r\n0\r\n\r\n")
        elif req_path == "/api/v1/stream-eof":
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\n"
            )
            writer.write(f"EOF1:{cn}|".encode())
            await writer.drain()
            await asyncio.wait_for(release_eof_part2.wait(), timeout=10)
            writer.write(b"EOF2:END")
        else:
            body = f"H1_OK:{cn}".encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/plain\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"Connection: close\r\n\r\n"
                + f"{len(body):x}\r\n".encode("ascii")
                + body
                + b"\r\n0\r\n\r\n"
            )
        await writer.drain()
        writer.close()

    # Support switching the upstream server ALPN offer to ["h2", "http/1.1"] after
    # a downstream connection has already entered HTTP/1.1 fallback, proving fallback
    # redials still offer only http/1.1 and never write HTTP/1.1 bytes over h2.
    srv_ctx_h1 = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx_h1.minimum_version = ssl.TLSVersion.TLSv1_2
    srv_ctx_h1.load_cert_chain(certfile=str(srv_cert), keyfile=str(srv_key))
    srv_ctx_h1.load_verify_locations(cafile=str(up_ca_path))
    srv_ctx_h1.verify_mode = ssl.CERT_REQUIRED
    srv_ctx_h1.set_alpn_protocols(["http/1.1"])

    srv_ctx_dual = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx_dual.minimum_version = ssl.TLSVersion.TLSv1_2
    srv_ctx_dual.load_cert_chain(certfile=str(srv_cert), keyfile=str(srv_key))
    srv_ctx_dual.load_verify_locations(cafile=str(up_ca_path))
    srv_ctx_dual.verify_mode = ssl.CERT_REQUIRED
    srv_ctx_dual.set_alpn_protocols(["h2", "http/1.1"])

    offer_dual_alpn = False
    dual_alpn_handshakes = 0

    def _switch_alpn(ssl_sock: ssl.SSLSocket, _name: str, _ctx: ssl.SSLContext) -> None:
        nonlocal dual_alpn_handshakes
        if offer_dual_alpn:
            dual_alpn_handshakes += 1
            ssl_sock.context = srv_ctx_dual

    srv_ctx_h1.sni_callback = _switch_alpn
    upstream = await asyncio.start_server(_http1_only_upstream, "127.0.0.1", 0, ssl=srv_ctx_h1)
    upstream_port = upstream.sockets[0].getsockname()[1]

    # Omit ca_file so the mTLS provider relies on the proxy's pinned fallback CA.
    shared_bundle = mtls_dir / "shared-fallback-ca.pem"
    shared_bundle.write_bytes(up_ca_path.read_bytes())
    provider = MtlsContextProvider(str(active_cert), key_file=str(active_key))
    proxy = EgressProxy(
        parse_rules([f"GET,POST,PUT {host}:{upstream_port}/api/v1/**"]),
        proxy_ca_cert,
        proxy_ca_key,
        upstream_ca_bundle=shared_bundle,
        block_private_destinations=False,
        credential_rewrites=[
            CredentialRewriteRule(host=host, scheme="bearer", real_secret="fallback-secret")
        ],
        mtls_identities=[
            MtlsIdentityRule(host=host, port=upstream_port, context_provider=provider)
        ],
    )
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(loop, "getaddrinfo", resolve_to_ips(["127.0.0.1"]))

    # Simulate another proxy startup truncating the shared ca-bundle.pem via write_bytes().
    shared_bundle.write_bytes(b"")

    try:
        # 1. 103 Early Hints followed by 200 OK delivers the final response cleanly.
        hdrs_103, body_103, _ = await asyncio.to_thread(
            h2_client_exchange,
            proxy_port,
            f"{host}:{upstream_port}",
            host,
            proxy_bundle,
            [
                (":method", "GET"),
                (":scheme", "https"),
                (":authority", f"{host}:{upstream_port}"),
                (":path", "/api/v1/early-hints"),
            ],
        )
        assert hdrs_103[":status"] == "200"
        assert body_103 == b"AFTER_103:h1-client-v1"
        assert seen_auth == ["Bearer fallback-secret"]

        # 2. Chunked streaming delivers part 1 BEFORE upstream sends part 2.
        hdrs_c, body_c, _ = await asyncio.to_thread(
            lambda: h2_client_exchange(
                proxy_port,
                f"{host}:{upstream_port}",
                host,
                proxy_bundle,
                [
                    (":method", "GET"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{upstream_port}"),
                    (":path", "/api/v1/stream-chunked"),
                ],
                on_data=lambda _chunk: loop.call_soon_threadsafe(release_chunked_part2.set),
            )
        )
        assert hdrs_c[":status"] == "200"
        assert body_c == b"CHUNK1:h1-client-v1|CHUNK2:END"

        # 3. EOF-delimited streaming also delivers part 1 BEFORE upstream closes.
        hdrs_e, body_e, _ = await asyncio.to_thread(
            lambda: h2_client_exchange(
                proxy_port,
                f"{host}:{upstream_port}",
                host,
                proxy_bundle,
                [
                    (":method", "GET"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{upstream_port}"),
                    (":path", "/api/v1/stream-eof"),
                ],
                on_data=lambda _chunk: loop.call_soon_threadsafe(release_eof_part2.set),
            )
        )
        assert hdrs_e[":status"] == "200"
        assert body_e == b"EOF1:h1-client-v1|EOF2:END"

        # 4. Rotating mTLS cert while shared_bundle is truncated still uses pinned fallback CA.
        (mtls_dir / "active.crt.tmp").write_bytes(c2_cert.read_bytes())
        (mtls_dir / "active.key.tmp").write_bytes(c2_key.read_bytes())
        (mtls_dir / "active.crt.tmp").replace(active_cert)
        (mtls_dir / "active.key.tmp").replace(active_key)

        hdrs2, body2, _ = await asyncio.to_thread(
            h2_client_exchange,
            proxy_port,
            f"{host}:{upstream_port}",
            host,
            proxy_bundle,
            [
                (":method", "GET"),
                (":scheme", "https"),
                (":authority", f"{host}:{upstream_port}"),
                (":path", "/api/v1/items"),
            ],
        )
        assert hdrs2[":status"] == "200"
        assert body2 == b"H1_OK:h1-client-v2"

        # 5. Dual-ALPN client completes a known-length 20 MiB PUT upload through HTTP/1.1
        # fallback via backpressured streaming (no 16 MiB buffering ceiling).
        upload_size = 20 * 1024 * 1024
        hdrs_put, body_put, _ = await asyncio.to_thread(
            lambda: h2_client_exchange(
                proxy_port,
                f"{host}:{upstream_port}",
                host,
                proxy_bundle,
                [
                    (":method", "PUT"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{upstream_port}"),
                    (":path", "/api/v1/upload-20m"),
                    ("content-length", str(upload_size)),
                ],
                request_body=b"U" * upload_size,
                alpn_protocols=("h2", "http/1.1"),
            )
        )
        assert hdrs_put[":status"] == "200"
        assert body_put == f"UPLOADED:{upload_size}:h1-client-v2".encode()

        # 6. Unknown-length POST streams over HTTP/1.1 fallback using chunked transfer-encoding.
        chunked_payload = b"C" * (256 * 1024)
        hdrs_post, body_post, _ = await asyncio.to_thread(
            lambda: h2_client_exchange(
                proxy_port,
                f"{host}:{upstream_port}",
                host,
                proxy_bundle,
                [
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{upstream_port}"),
                    (":path", "/api/v1/upload-chunked"),
                ],
                request_body=chunked_payload,
                alpn_protocols=("h2", "http/1.1"),
            )
        )
        assert hdrs_post[":status"] == "200"
        assert body_post == f"CHUNKED:{len(chunked_payload)}:h1-client-v2".encode()

        # 7. Early final 401 response during an in-progress upload reaches the client
        # without hanging, terminates upload work, and leaves the H2 tunnel usable.
        early_upload_size = 512 * 1024
        early_results = await asyncio.to_thread(
            lambda: h2_client_multi_stream_exchange(
                proxy_port,
                f"{host}:{upstream_port}",
                host,
                proxy_bundle,
                [
                    (
                        [
                            (":method", "PUT"),
                            (":scheme", "https"),
                            (":authority", f"{host}:{upstream_port}"),
                            (":path", "/api/v1/early-reject"),
                            ("content-length", str(early_upload_size)),
                        ],
                        b"E" * early_upload_size,
                    ),
                    (
                        [
                            (":method", "GET"),
                            (":scheme", "https"),
                            (":authority", f"{host}:{upstream_port}"),
                            (":path", "/api/v1/items"),
                        ],
                        b"",
                    ),
                ],
                sequential=True,
            )
        )
        (hdrs_401, body_401, _), (hdrs_after_401, body_after_401, _) = early_results
        assert hdrs_401[":status"] == "401"
        assert body_401 == b"EARLY_DENIED"
        assert hdrs_after_401[":status"] == "200"
        assert body_after_401 == b"H1_OK:h1-client-v2"
        assert dual_alpn_handshakes == 1

        # 8. TE: gzip response header is stripped cleanly; HTTP/2-illegal response header
        # promptly resets the stream rather than hanging.
        offer_dual_alpn = False
        hdrs_te, body_te, _ = await asyncio.to_thread(
            h2_client_exchange,
            proxy_port,
            f"{host}:{upstream_port}",
            host,
            proxy_bundle,
            [
                (":method", "GET"),
                (":scheme", "https"),
                (":authority", f"{host}:{upstream_port}"),
                (":path", "/api/v1/te-header"),
            ],
        )
        assert hdrs_te[":status"] == "200"
        assert "te" not in hdrs_te
        assert body_te == b"ok"

        hdrs_bad, _, _ = await asyncio.to_thread(
            h2_client_exchange,
            proxy_port,
            f"{host}:{upstream_port}",
            host,
            proxy_bundle,
            [
                (":method", "GET"),
                (":scheme", "https"),
                (":authority", f"{host}:{upstream_port}"),
                (":path", "/api/v1/bad-h2-header"),
            ],
        )
        assert hdrs_bad[":status"] == "502"

        # 9. Bidirectional trailers survive HTTP/2 <-> HTTP/1.1 chunked fallback.
        hdrs_tr, body_tr, resp_tr = await asyncio.to_thread(
            lambda: h2_client_exchange(
                proxy_port,
                f"{host}:{upstream_port}",
                host,
                proxy_bundle,
                [
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{upstream_port}"),
                    (":path", "/api/v1/trailers"),
                    ("trailer", "x-upload-checksum"),
                ],
                request_body=b"payload-with-trailer",
                request_trailers=[("x-upload-checksum", "sha256=req123")],
            )
        )
        assert hdrs_tr[":status"] == "200"
        assert body_tr == b"BODY:payload-with-trailer|REQ_TR:sha256=req123"
        assert resp_tr["x-resp-checksum"] == "sha256=resp456"
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


@pytest.mark.asyncio
async def test_proxy_h2_fallback_cancellation_truncation_and_window_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify RST_STREAM cancellation during HTTP/1.1 fallback head wait, truncated
    chunked response reset, and deterministic client connection send-window recovery
    when a buffered HTTP/2 upload is cancelled.
    """
    proxy_ca_cert, proxy_ca_key = ensure_ca(cache_dir=tmp_path / "proxy-ca")
    proxy_bundle = ensure_ca_bundle(proxy_ca_cert, cache_dir=tmp_path / "proxy-ca")

    up_ca, up_ca_key, up_ca_path = generate_mtls_ca(tmp_path / "edge-ca", "edge-ca")
    host = "edge.internal.example.com"
    srv_cert, srv_key = issue_mtls_leaf(
        tmp_path / "edge-ca",
        up_ca,
        up_ca_key,
        common_name=host,
        dns_names=(host,),
        client_auth=False,
    )

    # Part A: HTTP/1.1 upstream for head-wait cancel and truncated chunked response.
    slow_head_started = threading.Event()
    slow_head_closed = asyncio.Event()

    async def _edge_h1_upstream(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            req_path = raw_head.decode("latin-1").splitlines()[0].split(" ", 2)[1]
            if req_path == "/slow-head":
                slow_head_started.set()
                # Verify the proxy closes the upstream socket (EOF) after client RST_STREAM.
                eof_chunk = await asyncio.wait_for(reader.read(1), timeout=5)
                assert eof_chunk == b""
                slow_head_closed.set()
                return
            if req_path == "/truncated-chunk":
                writer.write(
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                    b"5\r\nhello\r\n"
                )
                await writer.drain()
                return
            body = b"EDGE_OK"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: "
                + str(len(body)).encode("ascii")
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
            await writer.drain()
        finally:
            writer.close()

    h1_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    h1_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    h1_ctx.load_cert_chain(certfile=str(srv_cert), keyfile=str(srv_key))
    h1_ctx.set_alpn_protocols(["http/1.1"])
    h1_srv = await asyncio.start_server(_edge_h1_upstream, "127.0.0.1", 0, ssl=h1_ctx)
    h1_port = h1_srv.sockets[0].getsockname()[1]

    proxy_h1 = EgressProxy(
        parse_rules([f"* {host}:{h1_port}/**"]),
        proxy_ca_cert,
        proxy_ca_key,
        upstream_ca_bundle=up_ca_path,
        block_private_destinations=False,
    )
    proxy_h1_port = await proxy_h1.start_tcp()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve_to_ips(["127.0.0.1"]))

    try:
        # 1. Client RST_STREAM while upstream withholds response headers closes upstream promptly.
        hdrs_ok, body_ok = await asyncio.to_thread(
            lambda: h2_client_reset_and_continue(
                proxy_h1_port,
                f"{host}:{h1_port}",
                host,
                proxy_bundle,
                [
                    (":method", "GET"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{h1_port}"),
                    (":path", "/slow-head"),
                ],
                [
                    (":method", "GET"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{h1_port}"),
                    (":path", "/fast-ok"),
                ],
                wait_before_reset=lambda: _require_event(slow_head_started),
            )
        )
        await asyncio.wait_for(slow_head_closed.wait(), timeout=5)
        assert hdrs_ok[":status"] == "200"
        assert body_ok == b"EDGE_OK"

        # 2. Truncated chunked response (including under zero downstream window) resets
        # with INTERNAL_ERROR and does not leak retained outbound response state.
        for initial_win in (None, 0):
            trunc_resets: list[int] = []
            hdrs_t, body_t, _ = await asyncio.to_thread(
                lambda w=initial_win, resets=trunc_resets: h2_client_exchange(
                    proxy_h1_port,
                    f"{host}:{h1_port}",
                    host,
                    proxy_bundle,
                    [
                        (":method", "GET"),
                        (":scheme", "https"),
                        (":authority", f"{host}:{h1_port}"),
                        (":path", "/truncated-chunk"),
                    ],
                    initial_window_size=w,
                    reset_code_out=resets,
                )
            )
            assert hdrs_t[":status"] == "200"
            if initial_win is None:
                assert body_t == b"hello"
            assert trunc_resets == [int(h2.errors.ErrorCodes.INTERNAL_ERROR)]
    finally:
        await proxy_h1.stop()
        h1_srv.close()
        await h1_srv.wait_closed()

    # Part B: HTTP/2 upstream with zero stream window; wait for SETTINGS ACK so the proxy
    # deterministically buffers client DATA before RST_STREAM, then assert window recovery.
    upstream_zero_window_acked = threading.Event()
    upstream_data_bytes = 0

    async def _zero_window_h2_upstream(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal upstream_data_bytes
        import h2.settings

        srv = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        srv.initiate_connection()
        srv.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 0})
        writer.write(srv.data_to_send())
        await writer.drain()
        try:
            while data := await reader.read(65536):
                for ev in srv.receive_data(data):
                    if isinstance(ev, h2.events.SettingsAcknowledged):
                        upstream_zero_window_acked.set()
                    elif isinstance(ev, h2.events.DataReceived):
                        upstream_data_bytes += len(ev.data)
                out = srv.data_to_send()
                if out:
                    writer.write(out)
                    await writer.drain()
        finally:
            writer.close()

    h2_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    h2_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    h2_ctx.load_cert_chain(certfile=str(srv_cert), keyfile=str(srv_key))
    h2_ctx.set_alpn_protocols(["h2"])
    h2_srv = await asyncio.start_server(_zero_window_h2_upstream, "127.0.0.1", 0, ssl=h2_ctx)
    h2_port = h2_srv.sockets[0].getsockname()[1]

    proxy_h2 = EgressProxy(
        parse_rules([{"grpc": f"{host}:{h2_port}", "methods": ["pkg.Svc/*"]}]),
        proxy_ca_cert,
        proxy_ca_key,
        upstream_ca_bundle=up_ca_path,
        block_private_destinations=False,
    )
    proxy_h2_port = await proxy_h2.start_tcp()
    try:
        initial_window, final_window = await asyncio.to_thread(
            lambda: h2_client_reset_buffered_upload(
                proxy_h2_port,
                f"{host}:{h2_port}",
                host,
                proxy_bundle,
                [
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{h2_port}"),
                    (":path", "/pkg.Svc/Upload"),
                    ("content-type", "application/grpc"),
                ],
                b"u" * 65535,
                wait_upstream_ready=lambda: _require_event(upstream_zero_window_acked),
            )
        )
        assert upstream_zero_window_acked.is_set()
        assert upstream_data_bytes == 0
        assert final_window == initial_window
    finally:
        await proxy_h2.stop()
        h2_srv.close()
        await h2_srv.wait_closed()


@pytest.mark.asyncio
async def test_proxy_h2_paused_stream_does_not_starve_other_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A paused HTTP/2 stream (65,535 bytes buffered at zero peer window) must not
    starve unrelated streams on the same connection in either download or upload
    direction.
    """
    import h2.settings

    proxy_ca_cert, proxy_ca_key = ensure_ca(cache_dir=tmp_path / "proxy-ca")
    proxy_bundle = ensure_ca_bundle(proxy_ca_cert, cache_dir=tmp_path / "proxy-ca")
    up_ca, up_ca_key, up_ca_path = generate_mtls_ca(tmp_path / "starve-ca", "starve-ca")
    host = "starve.internal.example.com"
    srv_cert, srv_key = issue_mtls_leaf(
        tmp_path / "starve-ca",
        up_ca,
        up_ca_key,
        common_name=host,
        dns_names=(host,),
        client_auth=False,
    )

    down_a_paused = threading.Event()
    up_a_paused = threading.Event()
    b_payload = b"B" * (32 * 1024)

    async def _starve_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        srv = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        srv.initiate_connection()
        srv.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 0})
        writer.write(srv.data_to_send())
        await writer.drain()
        req_paths: dict[int, str] = {}
        req_bodies: dict[int, bytearray] = {}
        try:
            while data := await reader.read(65536):
                for ev in srv.receive_data(data):
                    if isinstance(ev, h2.events.RequestReceived):
                        path = dict(ev.headers)[":path"]
                        req_paths[ev.stream_id] = path
                        req_bodies[ev.stream_id] = bytearray()
                        if path == "/pkg.Svc/DownPauseA":
                            srv.send_headers(
                                ev.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            # Send a full 65,535-byte stream window so A fills the proxy's
                            # per-stream buffer while client holds A at INITIAL_WINDOW_SIZE=0.
                            rem = 65535
                            while rem > 0:
                                n = min(rem, srv.max_outbound_frame_size)
                                srv.send_data(ev.stream_id, b"A" * n, end_stream=False)
                                rem -= n
                            writer.write(srv.data_to_send())
                            await writer.drain()
                            down_a_paused.set()
                        elif path == "/pkg.Svc/DownActiveB":
                            srv.send_headers(
                                ev.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            pos = 0
                            while pos < len(b_payload):
                                n = min(len(b_payload) - pos, srv.max_outbound_frame_size)
                                srv.send_data(
                                    ev.stream_id, b_payload[pos : pos + n], end_stream=False
                                )
                                pos += n
                            srv.send_headers(ev.stream_id, [("grpc-status", "0")], end_stream=True)
                        elif path == "/pkg.Svc/UpPauseA":
                            # Never grant stream window credit to A; wait briefly so the
                            # client's 65,535-byte upload fills the proxy's buffer for A.
                            up_a_paused.set()
                        elif path == "/pkg.Svc/UpActiveB":
                            # Grant window credit ONLY to B while A stays at 0.
                            srv.increment_flow_control_window(65535, stream_id=ev.stream_id)
                    elif isinstance(ev, h2.events.DataReceived):
                        req_bodies.setdefault(ev.stream_id, bytearray()).extend(ev.data)
                        if ev.flow_controlled_length > 0:
                            srv.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
                    elif isinstance(ev, h2.events.StreamEnded):
                        if req_paths.get(ev.stream_id) == "/pkg.Svc/UpActiveB":
                            got = bytes(req_bodies.pop(ev.stream_id, bytearray()))
                            srv.send_headers(
                                ev.stream_id,
                                [(":status", "200"), ("content-type", "application/grpc")],
                                end_stream=False,
                            )
                            srv.send_data(
                                ev.stream_id, f"UP:{len(got)}".encode(), end_stream=False
                            )
                            srv.send_headers(ev.stream_id, [("grpc-status", "0")], end_stream=True)
                out = srv.data_to_send()
                if out:
                    writer.write(out)
                    await writer.drain()
        finally:
            writer.close()

    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    srv_ctx.load_cert_chain(certfile=str(srv_cert), keyfile=str(srv_key))
    srv_ctx.set_alpn_protocols(["h2"])
    srv = await asyncio.start_server(_starve_upstream, "127.0.0.1", 0, ssl=srv_ctx)
    srv_port = srv.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules([{"grpc": f"{host}:{srv_port}", "methods": ["pkg.Svc/*"]}]),
        proxy_ca_cert,
        proxy_ca_key,
        upstream_ca_bundle=up_ca_path,
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve_to_ips(["127.0.0.1"]))
    try:
        # 1. Response direction: A paused at 0 window with 65,535 bytes buffered, B finishes.
        hdrs_down, body_down, tr_down = await asyncio.to_thread(
            lambda: h2_client_paused_stream_non_starvation(
                proxy_port,
                f"{host}:{srv_port}",
                host,
                proxy_bundle,
                stream_a_headers=[
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{srv_port}"),
                    (":path", "/pkg.Svc/DownPauseA"),
                    ("content-type", "application/grpc"),
                ],
                stream_b_headers=[
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{srv_port}"),
                    (":path", "/pkg.Svc/DownActiveB"),
                    ("content-type", "application/grpc"),
                ],
                initial_window_size=0,
                wait_a_paused=lambda: _require_event(down_a_paused),
                grant_b_receive_window=True,
            )
        )
        assert hdrs_down[":status"] == "200"
        assert body_down == b_payload
        assert tr_down["grpc-status"] == "0"

        # 2. Upload direction: A paused at 0 upstream window (65,535 B buffered), B finishes.
        hdrs_up, body_up, tr_up = await asyncio.to_thread(
            lambda: h2_client_paused_stream_non_starvation(
                proxy_port,
                f"{host}:{srv_port}",
                host,
                proxy_bundle,
                stream_a_headers=[
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{srv_port}"),
                    (":path", "/pkg.Svc/UpPauseA"),
                    ("content-type", "application/grpc"),
                ],
                stream_b_headers=[
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{srv_port}"),
                    (":path", "/pkg.Svc/UpActiveB"),
                    ("content-type", "application/grpc"),
                ],
                stream_a_body=b"A" * 65535,
                stream_b_body=b_payload,
                wait_a_paused=lambda: _require_event(up_a_paused),
            )
        )
        assert hdrs_up[":status"] == "200"
        assert body_up == f"UP:{len(b_payload)}".encode()
        assert tr_up["grpc-status"] == "0"
    finally:
        await proxy.stop()
        srv.close()
        await srv.wait_closed()


@pytest.mark.asyncio
async def test_proxy_h2_stalled_admission_does_not_block_active_stream_or_ping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Holding stream B's overflow upstream TLS handshake open must not stall PING ACKs
    or active stream A's RST_STREAM on the shared downstream H2 connection.
    """
    import h2.settings

    proxy_ca_cert, proxy_ca_key = ensure_ca(cache_dir=tmp_path / "proxy-ca")
    proxy_bundle = ensure_ca_bundle(proxy_ca_cert, cache_dir=tmp_path / "proxy-ca")
    up_ca, up_ca_key, up_ca_path = generate_mtls_ca(tmp_path / "admit-ca", "admit-ca")
    host = "admit.internal.example.com"
    srv_cert, srv_key = issue_mtls_leaf(
        tmp_path / "admit-ca",
        up_ca,
        up_ca_key,
        common_name=host,
        dns_names=(host,),
        client_auth=False,
    )

    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    srv_ctx.load_cert_chain(certfile=str(srv_cert), keyfile=str(srv_key))
    srv_ctx.set_alpn_protocols(["h2"])

    loop = asyncio.get_running_loop()
    conn_count = 0
    a_ready = threading.Event()
    b_handshake_stalled = threading.Event()
    a_reset_observed = threading.Event()
    release_b_handshake = asyncio.Event()

    async def _raw_tcp_upstream(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal conn_count
        conn_count += 1
        conn_id = conn_count
        if conn_id == 2:
            # Stall TLS handshake for stream B's overflow upstream dial until released,
            # pausing reads so ClientHello stays buffered in the kernel until start_tls.
            writer.transport.pause_reading()
            b_handshake_stalled.set()
            await asyncio.wait_for(release_b_handshake.wait(), timeout=5)
            writer.transport.resume_reading()
        await writer.start_tls(srv_ctx)
        srv = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        srv.initiate_connection()
        srv.update_settings({h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: 1})
        writer.write(srv.data_to_send())
        await writer.drain()
        try:
            while data := await reader.read(65536):
                for ev in srv.receive_data(data):
                    if isinstance(ev, h2.events.SettingsAcknowledged) and conn_id == 1:
                        a_ready.set()
                    elif isinstance(ev, h2.events.StreamReset) and conn_id == 1:
                        a_reset_observed.set()
                    elif isinstance(ev, h2.events.RequestReceived) and conn_id == 2:
                        srv.send_headers(
                            ev.stream_id,
                            [(":status", "200"), ("content-type", "application/grpc")],
                            end_stream=False,
                        )
                        srv.send_data(ev.stream_id, b"B_AFTER_RELEASE", end_stream=False)
                        srv.send_headers(ev.stream_id, [("grpc-status", "0")], end_stream=True)
                out = srv.data_to_send()
                if out:
                    writer.write(out)
                    await writer.drain()
        finally:
            writer.close()

    raw_srv = await asyncio.start_server(_raw_tcp_upstream, "127.0.0.1", 0)
    srv_port = raw_srv.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules([{"grpc": f"{host}:{srv_port}", "methods": ["pkg.Svc/*"]}]),
        proxy_ca_cert,
        proxy_ca_key,
        upstream_ca_bundle=up_ca_path,
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(loop, "getaddrinfo", resolve_to_ips(["127.0.0.1"]))
    try:
        got_ping, hdrs_b, body_b = await asyncio.to_thread(
            lambda: h2_client_stalled_admission_liveness(
                proxy_port,
                f"{host}:{srv_port}",
                host,
                proxy_bundle,
                stream_a_headers=[
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{srv_port}"),
                    (":path", "/pkg.Svc/HoldA"),
                    ("content-type", "application/grpc"),
                ],
                stream_b_headers=[
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{srv_port}"),
                    (":path", "/pkg.Svc/StalledB"),
                    ("content-type", "application/grpc"),
                ],
                wait_a_ready=lambda: _require_event(a_ready),
                wait_b_stalled=lambda: _require_event(b_handshake_stalled),
                wait_a_reset_observed=lambda: _require_event(a_reset_observed),
                release_b_handshake=lambda: loop.call_soon_threadsafe(release_b_handshake.set),
            )
        )
        assert got_ping is True
        assert a_reset_observed.is_set()
        assert hdrs_b[":status"] == "200"
        assert body_b == b"B_AFTER_RELEASE"
    finally:
        await proxy.stop()
        raw_srv.close()
        await raw_srv.wait_closed()


# ------------------------------------------------------------------
# 7. Terminal parity: credential_proxy (mTLS + HTTP) & credential-free
# ------------------------------------------------------------------


def test_terminal_bootstrap_egress_proxy_wires_mtls_http_creds_and_credential_free(
    tmp_path: Path,
) -> None:
    """Exercise TerminalInstance._bootstrap_egress_proxy with real CA discovery in an
    isolated HOME subprocess (no monkeypatching of project CA functions).
    """
    import subprocess
    import sys

    if sys.platform == "win32":
        pytest.skip("egress proxy terminal bootstrap requires POSIX")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    secrets_dir = tmp_path / "secrets"
    isolated_home = tmp_path / "home"
    isolated_home.mkdir()
    ca_cert, ca_key, ca_path = generate_mtls_ca(secrets_dir)
    cert_path, key_path = issue_mtls_leaf(
        secrets_dir, ca_cert, ca_key, common_name="term-client", client_auth=True
    )

    script = """
import os
from pathlib import Path
from omnigent.inner.datamodel import (
    CredentialProxyEntry,
    CredentialProxySpec,
    CredentialSourceSpec,
    MtlsCredentialEntry,
)
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.inner.terminal import TerminalInstance

workspace = Path(os.environ["TEST_WORKSPACE"])
cert_path = Path(os.environ["TEST_CERT_PATH"])
key_path = Path(os.environ["TEST_KEY_PATH"])
ca_path = Path(os.environ["TEST_CA_PATH"])
expected_ca_root = (Path(os.environ["HOME"]) / ".cache" / "omnigent-egress").resolve()

# 1. Credential-free terminal keeps require_auth=False and uses real CA discovery.
plain_policy = SandboxPolicy(
    backend_type="darwin_seatbelt",
    active=True,
    read_roots=[],
    write_roots=[workspace],
    write_files=[],
    allow_network=False,
)
plain_term = TerminalInstance(
    name="plain-term",
    session_key="test",
    socket_path=workspace / "plain.sock",
    private_dir=workspace,
    command="/bin/sh",
    args=[],
    egress_rules=["GET api.example.com/**"],
    sandbox_policy=plain_policy,
)
plain_term.launch_cwd = str(workspace)
plain_env = {}
try:
    plain_term._bootstrap_egress_proxy(plain_policy, plain_env)
    assert plain_term._egress_handle is not None
    assert plain_term._egress_handle.auth_token is None
    assert "@" not in plain_env["HTTPS_PROXY"]
    assert (expected_ca_root / "ca.pem").is_file()
    assert plain_term._egress_handle.ca_bundle_path.is_file()
finally:
    plain_term._stop_network_brokers()

# 2. Terminal with mTLS + HTTP credential_proxy requires auth, protects keys, and scrubs env.
cred_policy = SandboxPolicy(
    backend_type="darwin_seatbelt",
    active=True,
    read_roots=[],
    write_roots=[workspace],
    write_files=[],
    allow_network=False,
    credential_proxy=CredentialProxySpec(
        entries=[
            CredentialProxyEntry(
                host="api.internal.example.com",
                scheme="bearer",
                source=CredentialSourceSpec(kind="env", env="OA_TERM_TEST_TOKEN"),
            )
        ],
        mtls=[
            MtlsCredentialEntry(
                host="cache.internal.example.com",
                port=444,
                cert_file=str(cert_path),
                key_file=str(key_path),
                ca_file=str(ca_path),
                allowed_cidrs=("10.0.0.0/8",),
            )
        ],
    ),
)
terminal = TerminalInstance(
    name="mtls-term",
    session_key="test",
    socket_path=workspace / "tmux.sock",
    private_dir=workspace,
    command="/bin/sh",
    args=[],
    egress_rules=[
        "GET api.internal.example.com/**",
        {"grpc": "cache.internal.example.com:444", "methods": ["pkg.Svc/*"]},
    ],
    sandbox_policy=cred_policy,
)
terminal.launch_cwd = str(workspace)
env = {"OA_TERM_TEST_TOKEN": "should-be-scrubbed"}
try:
    updated_policy = terminal._bootstrap_egress_proxy(cred_policy, env)
    assert terminal._egress_handle is not None
    assert terminal._egress_handle.auth_token is not None
    assert f"omnigent:{terminal._egress_handle.auth_token}@" in env["HTTPS_PROXY"]
    assert "OA_TERM_TEST_TOKEN" not in env
    assert env["GRPC_DEFAULT_SSL_ROOTS_FILE_PATH"] == str(
        terminal._egress_handle.ca_bundle_path
    )
    assert updated_policy.credential_source_paths is not None
    assert cert_path.resolve() in updated_policy.credential_source_paths
    assert key_path.resolve() in updated_policy.credential_source_paths
    assert (
        "cache.internal.example.com",
        444,
    ) in terminal._egress_handle._proxy._mtls_by_target
    assert set(terminal._egress_handle._proxy._cred_by_host) == {"api.internal.example.com"}
finally:
    terminal._stop_network_brokers()
"""
    sub_env = {
        **os.environ,
        "HOME": str(isolated_home),
        "OA_TERM_TEST_TOKEN": "real-term-secret",
        "TEST_WORKSPACE": str(workspace),
        "TEST_CERT_PATH": str(cert_path),
        "TEST_KEY_PATH": str(key_path),
        "TEST_CA_PATH": str(ca_path),
    }
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=sub_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
