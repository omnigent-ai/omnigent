"""``stored_item_api_fields`` must equal main's data fields for an item, or decline.

It validates the stored JSON with the item's data model and dumps it, which is what
``parse_item_data`` + ``to_api_dict`` emit for the same row; whatever it declines, the
caller renders through the entity path. These tests compare it with that path over
generated stored data and pin which inputs fall back.
"""

from __future__ import annotations

import json
import random
from typing import Any

import pytest
from pydantic import BaseModel

from omnigent.entities.conversation import (
    ConversationItem,
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
    ReasoningData,
    parse_item_data,
    stored_item_api_fields,
)

_COMMON_KEYS = ("id", "response_id", "type", "status", "created_at", "created_by")

_ITEM_TYPES = {
    MessageData: "message",
    FunctionCallData: "function_call",
    FunctionCallOutputData: "function_call_output",
    ReasoningData: "reasoning",
}


def _model_path_fields(item_type: str, raw: object) -> dict[str, Any] | None:
    """The data fields ``to_api_dict`` emits for *raw*, or ``None`` when the model rejects it."""
    try:
        data = parse_item_data(item_type, raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    item = ConversationItem(
        id="item", type=item_type, status="completed", response_id="resp", created_at=1, data=data
    ).to_api_dict()
    return {key: value for key, value in item.items() if key not in _COMMON_KEYS}


_STRINGS = ["", "agent-a", "x" * 64, "x" * 65, "héllo 😀", "nul\x00", "lone \ud800 surrogate"]
_OTHERS: list[Any] = [None, 0, 1, 2.5, True, False, [], {}, ["s"], {"k": "v"}]
_BLOCK_VALUES: list[Any] = ["text", None, 3, True, [1, None], {"n": None}, "x\ud800"]


def _pick(rng: random.Random, usual: list[Any], unusual: list[Any]) -> Any:
    """Mostly a value the field accepts unchanged, sometimes one it coerces or rejects."""
    return rng.choice(usual if rng.random() < 0.9 else unusual)


def _random_block(rng: random.Random) -> Any:
    if rng.random() < 0.02:
        return rng.choice(["not-a-block", 3, None, []])
    block: dict[str, Any] = {"type": rng.choice(["input_text", "output_text", "summary_text"])}
    if rng.random() < 0.02:
        block["type"] = "_omnigent_framework_notice"
    for key in rng.sample(["text", "annotations", "id", "nested"], rng.randrange(0, 4)):
        block[key] = _pick(rng, _STRINGS, _BLOCK_VALUES)
        if key == "nested" and rng.random() < 0.1:
            block[key] = [{"type": "_omnigent_framework_notice"}]
    return block


def _random_value(rng: random.Random, field: str) -> Any:
    if field in ("content", "summary"):
        if rng.random() < 0.05:
            return rng.choice(_OTHERS)
        return [_random_block(rng) for _ in range(rng.randrange(0, 4))]
    if field == "role":
        return _pick(rng, ["user", "assistant"], ["system", None, 1])
    if field == "startup_options":
        return _pick(rng, [None], [{}, {"automatic": "loop"}, {"tools": "bad"}, "bad"])
    if field in ("is_meta", "user_authored", "interrupted"):
        return _pick(rng, [True, False], [None, 0, 1, "true"])
    if field in ("type", "unknown"):
        return rng.choice(_STRINGS + _OTHERS)
    return _pick(rng, [*_STRINGS, None], _OTHERS)


@pytest.mark.parametrize("model", list(_ITEM_TYPES), ids=lambda model: model.__name__)
def test_fields_match_the_model_path_on_generated_data(model: type[BaseModel]) -> None:
    """Generated stored data maps to exactly main's data fields, or falls back to them."""
    item_type = _ITEM_TYPES[model]
    rng = random.Random(f"stored-item-api-fields:{item_type}")
    names = [*model.model_fields, "type", "unknown"]
    mapped = 0
    for _ in range(4000):
        raw = {
            name: _random_value(rng, name)
            for name in rng.sample(names, rng.randrange(len(names) // 2, len(names) + 1))
        }
        stored = json.dumps(raw)
        fields = stored_item_api_fields(item_type, stored)
        if fields is None:
            continue
        expected = _model_path_fields(item_type, json.loads(stored))
        assert expected is not None, f"mapped data the model rejects: {stored}"
        assert json.dumps(fields) == json.dumps(expected), stored
        mapped += 1
    assert mapped >= 100, f"only {mapped} generated rows took the mapped path"


@pytest.mark.parametrize(
    "data",
    [
        {"role": "user", "content": [], "is_meta": 1},
        {"role": "user", "content": [], "startup_options": {}},
    ],
    ids=["is_meta_coerced", "startup_options_defaults"],
)
def test_coerced_and_nested_data_match_main(data: dict[str, Any]) -> None:
    """The model's lax coercions and nested defaults come out exactly as main renders them."""
    stored = json.dumps(data)
    fields = stored_item_api_fields("message", stored)
    expected = _model_path_fields("message", json.loads(stored))
    assert fields is not None
    assert expected is not None
    assert json.dumps(fields) == json.dumps(expected)


@pytest.mark.parametrize(
    ("item_type", "data"),
    [
        ("compaction", {"summary": "s", "last_item_id": "i", "token_count": 1}),
        ("error", {"source": "llm", "code": "c", "message": "m"}),
        ("slash_command", {"agent": "a", "name": "n", "arguments": ""}),
    ],
)
def test_other_item_types_fall_back(item_type: str, data: dict[str, Any]) -> None:
    assert stored_item_api_fields(item_type, json.dumps(data)) is None


@pytest.mark.parametrize(
    ("item_type", "data"),
    [
        ("message", {"role": "user", "content": [], "phase": "commentary"}),
        ("function_call", {"agent": "a", "name": "n", "arguments": {}, "call_id": "c"}),
        ("reasoning", {"agent": "a", "summary": [{"type": "summary_text", "text": 1}]}),
    ],
)
def test_data_the_model_rejects_falls_back(item_type: str, data: dict[str, Any]) -> None:
    """Main fails these rows, so the caller's entity path must see them to fail them too."""
    assert _model_path_fields(item_type, data) is None
    assert stored_item_api_fields(item_type, json.dumps(data)) is None


@pytest.mark.parametrize(
    ("stored", "error"),
    [('{"role":', json.JSONDecodeError), ("[]", TypeError), ('"text"', TypeError)],
    ids=["malformed", "array", "string"],
)
def test_malformed_or_non_object_data_falls_back(stored: str, error: type[Exception]) -> None:
    """Main's read raises on these rows; falling back lets the entity path raise the same."""
    assert stored_item_api_fields("message", stored) is None
    with pytest.raises(error):
        parse_item_data("message", json.loads(stored))
