"""Synthetic output and its expected credential redaction."""

import json
from typing import Any


def pem_marker(kind: str, label: str) -> str:
    return "".join(("-----", kind, " ", label, "-----"))


def pem_block(label: str) -> str:
    return "\n".join((pem_marker("BEGIN", label), "example", pem_marker("END", label)))


def credential_output(token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    labels = (
        "PRIVATE KEY",
        "RSA PRIVATE KEY",
        "EC PRIVATE KEY",
        "DSA PRIVATE KEY",
        "ENCRYPTED PRIVATE KEY",
        "OPENSSH PRIVATE KEY",
    )
    certificate = pem_block("CERTIFICATE")
    public_key = pem_block("PUBLIC KEY")
    incomplete = "prefix kept\n" + (pem_marker("BEGIN", "PRIVATE KEY") + "\n") * 10_000
    content = [
        token,
        f"X-Omnigent-Runner-Tunnel-Token: {token}",
        json.dumps({"headers": {"X-Omnigent-Runner-Tunnel-Token": token}}),
        "q" * 43,
        *[pem_block(label) for label in labels],
        certificate,
        public_key,
        incomplete,
        f"before {pem_marker('BEGIN', 'RSA PRIVATE KEY')}\n{pem_block('EC PRIVATE KEY')} after",
    ]
    expected = [
        "[REDACTED]",
        "X-Omnigent-Runner-Tunnel-Token: [REDACTED]",
        json.dumps({"headers": {"X-Omnigent-Runner-Tunnel-Token": "[REDACTED]"}}),
        "q" * 43,
        *["[REDACTED]" for _ in labels],
        certificate,
        public_key,
        incomplete,
        f"before {pem_marker('BEGIN', 'RSA PRIVATE KEY')}\n[REDACTED] after",
    ]
    return (
        {"nested": [{"output": content}], "labels": {token: {"copy": token}}},
        {"nested": [{"output": expected}], "labels": {"[REDACTED]": {"copy": "[REDACTED]"}}},
    )
