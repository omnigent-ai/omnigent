"""Synthetic output and its expected credential redaction."""

import json
from typing import Any


def pem_marker(kind: str, label: str) -> str:
    return "".join(("-----", kind, " ", label, "-----"))


def pem_block(label: str) -> str:
    return "\n".join((pem_marker("BEGIN", label), "example", pem_marker("END", label)))


def credential_neighbor_output(
    identifier: str = "resp_stage_0123_Test_tes",
) -> tuple[str, dict[str, str], dict[str, str]]:
    token = "test"
    output = {"id": identifier, "model": token, "status": "completed"}
    return token, output, {**output, "model": "[REDACTED]"}


def sse_redaction_output(case: str, token: str) -> tuple[bytes, bytes, str]:
    if case == "no-space":
        clean = json.dumps({"text": "[REDACTED]"})
        return (
            ("data:" + json.dumps({"text": token}) + "\n\n").encode(),
            ("data: " + clean + "\n\n").encode(),
            clean,
        )
    if case == "private-key":
        body = (
            "event: output\r\ndata: prefix kept\r"
            + "data:"
            + pem_marker("BEGIN", "RSA PRIVATE KEY")
            + "\n"
            + "id: frame-1\r\ndata: first body line\rdata:second body line\n"
            + "data:"
            + pem_marker("END", "RSA PRIVATE KEY")
            + "\r\n"
            + "data: suffix kept\n\n"
        )
        clean = "prefix kept\n[REDACTED]\nsuffix kept"
        return (
            body.encode(),
            b"event: output\ndata: prefix kept\ndata: [REDACTED]\n"
            b"data: suffix kept\nid: frame-1\n\n",
            clean,
        )
    if case == "mixed-data":
        clean = json.dumps({"text": "[REDACTED]", "kept": "ordinary"})
        return (
            (
                'event: output\r\ndata:{\r\ndata:  "text": "'
                + token
                + '",\r\ndata:"kept": "ordinary"}\r\nretry: 50\r\n\r\n'
            ).encode(),
            ("event: output\ndata: " + clean + "\nretry: 50\n\n").encode(),
            clean,
        )
    assert case == "benign"
    body = (
        b"event: output\rid: frame-1\nretry: 50\r\n: comment\n"
        b"x-extra: kept\r\ndata: ordinary\rdata:  output\r\r"
    )
    return body, body, "ordinary\n output"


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
    pgp_public_key = pem_block("PGP PUBLIC KEY BLOCK")
    dashed_key = "\n".join(
        (
            pem_marker("BEGIN", "RSA PRIVATE KEY"),
            "before",
            "-" * 40,
            "after",
            pem_marker("END", "RSA PRIVATE KEY"),
        )
    )
    # The two keys share the five dashes between END and the next BEGIN.
    shared_dashes = pem_block("RSA PRIVATE KEY") + pem_block("RSA PRIVATE KEY").removeprefix(
        "-----"
    )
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
        pem_block("PGP PRIVATE KEY BLOCK"),
        pgp_public_key,
        dashed_key,
        f"before {shared_dashes} after",
    ]
    expected = [
        "[REDACTED]",
        "X-Omnigent-Runner-Tunnel-Token: [REDACTED]",
        json.dumps({"headers": {"X-Omnigent-Runner-Tunnel-Token": "[REDACTED]"}}),
        "q" * 43,
        *["[REDACTED]" for _ in labels],
        certificate,
        public_key,
        "prefix kept\n" + "[REDACTED]" * 10_000,
        "before [REDACTED][REDACTED] after",
        "[REDACTED]",
        pgp_public_key,
        "[REDACTED]",
        "before [REDACTED][REDACTED] after",
    ]
    return (
        {"nested": [{"output": content}], "labels": {token: {"copy": token}}},
        {"nested": [{"output": expected}], "labels": {"[REDACTED]": {"copy": "[REDACTED]"}}},
    )
