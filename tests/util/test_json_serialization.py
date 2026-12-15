"""Transport-safe JSON preserves text without copying already-safe ASCII."""

from __future__ import annotations

import json

import pytest

from omnigent.util.json_serialization import json_dumps_transport_safe


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"text": "hello"}, '{"text": "hello"}'),
        ({"text": 'line\n"quoted"'}, '{"text": "line\\n\\"quoted\\""}'),
        ({"text": "caf\u00e9 \u6f22\U0001f642"}, '{"text": "caf\u00e9 \u6f22\U0001f642"}'),
        ({"text": "\ud800"}, '{"text": "\\ud800"}'),
        ({"text": "\udfff"}, '{"text": "\\udfff"}'),
        ({"\udcff": "value"}, '{"\\udcff": "value"}'),
        ({"items": ["a", {"text": "\udfff"}]}, '{"items": ["a", {"text": "\\udfff"}]}'),
        ({"text": r"literal \udcff"}, '{"text": "literal \\\\udcff"}'),
        ([None, True, 42, 1.5], "[null, true, 42, 1.5]"),
    ],
    ids=[
        "ascii",
        "escaped-ascii",
        "readable-unicode",
        "high-surrogate",
        "low-surrogate",
        "surrogate-key",
        "nested-surrogate",
        "literal-escape",
        "json-types",
    ],
)
def test_transport_safe_json_preserves_text(value: object, expected: str) -> None:
    result = json_dumps_transport_safe(value)
    assert result == expected
    assert json.loads(result.encode("utf-8")) == value


def test_ascii_json_reuses_the_serialized_string(monkeypatch: pytest.MonkeyPatch) -> None:
    dumps = json.dumps
    serialized: str | None = None

    def capture_serialized(value: object, *, ensure_ascii: bool) -> str:
        nonlocal serialized
        serialized = dumps(value, ensure_ascii=ensure_ascii)
        return serialized

    # Capture real serialization to check the no-copy contract without a timing budget.
    monkeypatch.setattr(json, "dumps", capture_serialized)
    result = json_dumps_transport_safe({"output": "x" * 262_144})

    assert json.loads(result) == {"output": "x" * 262_144}
    assert result is serialized
