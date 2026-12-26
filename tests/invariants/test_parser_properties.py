"""Deterministic differential and identifier properties for parser boundaries."""

from __future__ import annotations

import io
import json
import random
import uuid
from urllib.parse import quote

import httpx
import pytest
import yaml

from omnigent.cli_auth import project_routing_key
from omnigent.planes.routes import PROJECT_ROUTE_HANDLERS
from omnigent.util import yaml_load
from omnigent.util.server_url import ServerUrl, org_id_from_url
from omnigent.util.uuid import InvalidUuidError, normalize_uuid, parse_uuid, uuid_to_bytes


class NonSeekable(io.StringIO):
    def tell(self) -> int:
        raise io.UnsupportedOperation("not seekable")

    def seek(self, *args: object) -> int:
        raise io.UnsupportedOperation("not seekable")


def _yaml_outcome(text: str, *, wrapped: bool, stream: bool) -> tuple[str, str]:
    source = io.StringIO(text) if stream else text
    try:
        result = yaml_load.load(source) if wrapped else yaml.load(source, Loader=yaml.SafeLoader)
        return "value", repr(result)
    except yaml.YAMLError as exc:
        return "error", f"{type(exc).__name__}: {exc}"


def test_yaml_seeded_differential_corpus() -> None:
    rng = random.Random(73031)
    corpus = [
        "",
        "a: !\n",
        "a:\n",
        "a: &x [one, 2]\nb: *x\n",
        "a:\t1\n",
        "a:\n\tb: 1\n",
        "text: café\n",
        "a: [broken\n",
        "value: *missing\n",
    ]
    values = [None, True, False, 0, -1, "café", "e\u0301", "猫", "\\n", ""]
    for index in range(80):
        tree = {f"key-{index}": [rng.choice(values), {"nested": rng.choice(values)}]}
        corpus.append(json.dumps(tree, ensure_ascii=False))
    for text in corpus:
        expected = _yaml_outcome(text, wrapped=False, stream=False)
        assert _yaml_outcome(text, wrapped=True, stream=False) == expected, text
        assert _yaml_outcome(text, wrapped=True, stream=True) == _yaml_outcome(
            text, wrapped=False, stream=True
        ), text


def test_yaml_stream_and_depth_limits() -> None:
    text = "item: [1, 2]\n"
    assert yaml.load(NonSeekable(text), Loader=yaml.SafeLoader) == {"item": [1, 2]}
    if yaml_load._LibYamlParser is not None:
        # The fast path rewinds streams and currently requires seekability.
        with pytest.raises(io.UnsupportedOperation):
            yaml_load.load(NonSeekable(text))
    else:
        assert yaml_load.load(NonSeekable(text)) == {"item": [1, 2]}
    deep = "[" * 1500 + "0" + "]" * 1500
    with pytest.raises(RecursionError):
        yaml.load(deep, Loader=yaml.SafeLoader)
    with pytest.raises(RecursionError):
        yaml_load.load(deep)


def test_project_routing_corpus() -> None:
    rng = random.Random(62897)
    for method, template in PROJECT_ROUTE_HANDLERS:
        for prefix in ("", "/api/2.0/omnigent"):
            project = f"project-{rng.randrange(1_000_000)}"
            route = template.format(project_id=project, ticket_id="ticket", session_id="session")
            url = httpx.URL(f"https://example.test{prefix}{route}?q=other#fragment")
            assert project_routing_key(url, method) == project
            assert project_routing_key(url, "OPTIONS") is None
            assert project_routing_key(url, method.lower()) is None
    for project in ("space name", "café", "name_~-.123"):
        url = httpx.URL(f"https://example.test/v1/projects/{quote(project, safe='')}/factory")
        assert project_routing_key(url, "GET") == project
    # HTTPX decodes encoded slashes before route matching.
    assert (
        project_routing_key(httpx.URL("https://example.test/v1/projects/a%2Fb/factory"), "GET")
        is None
    )
    assert project_routing_key(httpx.URL("https://example.test/v1/sessions/a"), "GET") is None
    assert (
        project_routing_key(httpx.URL("https://example.test/v1/projects/a/unknown"), "GET") is None
    )


def test_uuid_normalization_seeded_corpus() -> None:
    rng = random.Random(99811)
    for _ in range(100):
        number = uuid.UUID(int=rng.getrandbits(128))
        for spelling in (number.hex, number.hex.upper(), str(number), f"conv_{number.hex}"):
            assert uuid_to_bytes(spelling) == number.bytes
            assert parse_uuid(spelling) == number.hex
            assert normalize_uuid(normalize_uuid(spelling)) == number.hex
    for value in ("", "é", "e\u0301", "\x00", "f" * 1000, "other_" + "f" * 32):
        assert parse_uuid(value) is None
        assert normalize_uuid(normalize_uuid(value)) == value
        with pytest.raises(InvalidUuidError):
            uuid_to_bytes(value)


def test_server_url_selector_normalization() -> None:
    rng = random.Random(421)
    for _ in range(50):
        selector = str(rng.randrange(1, 10**9))
        raw = f"https://example.test/api/2.0/omnigent/?o={selector}#fragment"
        parsed = ServerUrl(raw)
        assert parsed.api_base == "https://example.test/api/2.0/omnigent"
        assert parsed.org_id == selector == org_id_from_url(raw)
        assert ServerUrl(parsed.api_base, parsed.org_id) == parsed
        assert parsed.display == f"https://example.test/omnigent?o={selector}"
    assert org_id_from_url("https://example.test/?o=") is None
