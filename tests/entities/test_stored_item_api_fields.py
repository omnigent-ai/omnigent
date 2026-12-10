"""``stored_item_api_fields`` must equal the data model's dump or decline.

The mapper reproduces ``parse_item_data`` + ``to_api_dict`` for the common item types
without building models. These tests pin the models it mirrors, so a new field or
validator fails here until the mapper is updated, and compare it with the model path
over generated stored data.
"""

from __future__ import annotations

import json
import random
from typing import Any, Literal

import pytest
from pydantic import BaseModel

from omnigent.entities.conversation import (
    ConversationItem,
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
    ReasoningData,
    StartupInputOptions,
    parse_item_data,
    stored_item_api_fields,
)

_COMMON_KEYS = ("id", "response_id", "type", "status", "created_at", "created_by")

# (field, serialization alias, default, has exclude_if, annotation) in declaration order.
_PINNED_FIELDS: dict[type[BaseModel], list[tuple[str, str | None, Any, bool, Any]]] = {
    MessageData: [
        ("role", None, ..., False, Literal["user", "assistant"]),
        ("content", None, ..., False, list[dict[str, Any]]),
        ("agent", "model", None, False, str | None),
        ("is_meta", None, False, True, bool),
        ("user_authored", None, False, True, bool),
        ("origin", None, None, True, str | None),
        ("subagent_return_id", None, None, True, str | None),
        ("interrupted", None, False, True, bool),
        ("stream_message_id", None, None, False, str | None),
        ("phase", None, None, True, str | None),
        ("startup_options", None, None, True, StartupInputOptions | None),
    ],
    FunctionCallData: [
        ("agent", "model", ..., False, str),
        ("name", None, ..., False, str),
        ("arguments", None, ..., False, str),
        ("call_id", None, ..., False, str),
        ("namespace", None, None, True, str | None),
    ],
    FunctionCallOutputData: [
        ("call_id", None, ..., False, str),
        ("output", None, ..., False, str),
        ("subagent_return_id", None, None, True, str | None),
    ],
    ReasoningData: [
        ("agent", "model", ..., False, str),
        ("summary", None, ..., False, list[dict[str, str]]),
        ("content", None, None, False, list[dict[str, str]] | None),
        ("encrypted_content", None, None, False, str | None),
    ],
}

_PINNED_VALIDATORS: dict[type[BaseModel], tuple[set[str], set[str]]] = {
    MessageData: (
        {"reject_framework_blocks", "drop_malformed_label"},
        {"check_agent_for_assistant"},
    ),
    FunctionCallData: (set(), set()),
    FunctionCallOutputData: (set(), set()),
    ReasoningData: (set(), set()),
}

_ITEM_TYPES = {
    MessageData: "message",
    FunctionCallData: "function_call",
    FunctionCallOutputData: "function_call_output",
    ReasoningData: "reasoning",
}


@pytest.mark.parametrize("model", list(_PINNED_FIELDS), ids=lambda model: model.__name__)
def test_mapped_models_are_unchanged(model: type[BaseModel]) -> None:
    """A changed field or validator must be mirrored in ``stored_item_api_fields``."""
    fields = [
        (
            name,
            info.serialization_alias,
            ... if info.is_required() else info.default,
            info.exclude_if is not None,
            info.annotation,
        )
        for name, info in model.model_fields.items()
    ]
    assert fields == _PINNED_FIELDS[model]
    # A constraint such as ``max_length`` would make the model reject what the mapper passes.
    assert not any(info.metadata for info in model.model_fields.values())
    decorators = model.__pydantic_decorators__
    assert (set(decorators.field_validators), set(decorators.model_validators)) == (
        _PINNED_VALIDATORS[model]
    )
    assert not decorators.field_serializers and not decorators.model_serializers
    assert model.model_config.get("extra") in (None, "ignore")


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


@pytest.mark.parametrize("model", list(_PINNED_FIELDS), ids=lambda model: model.__name__)
def test_mapper_matches_model_path_on_generated_data(model: type[BaseModel]) -> None:
    """Generated stored data maps to exactly the model's dump, or the model gets it."""
    item_type = _ITEM_TYPES[model]
    rng = random.Random(f"stored-item-api-fields:{item_type}")
    names = [field for field, *_ in _PINNED_FIELDS[model]] + ["type", "unknown"]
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
    ("item_type", "data"),
    [
        ("compaction", {"summary": "s", "last_item_id": "i", "token_count": 1}),
        ("error", {"source": "llm", "code": "c", "message": "m"}),
        ("slash_command", {"agent": "a", "name": "n", "arguments": ""}),
        ("message", {"role": "user", "content": [], "is_meta": 1}),
        ("message", {"role": "user", "content": [], "startup_options": {}}),
        ("message", {"role": "user", "content": [], "phase": "commentary"}),
        ("function_call", {"agent": "a", "name": "n", "arguments": {}, "call_id": "c"}),
        ("reasoning", {"agent": "a", "summary": [{"type": "summary_text", "text": 1}]}),
    ],
)
def test_mapper_declines_what_needs_the_model(item_type: str, data: dict[str, Any]) -> None:
    """Unmapped types, coercions, nested models and rejected shapes go to the model."""
    assert stored_item_api_fields(item_type, json.dumps(data)) is None


def test_mapper_reads_non_object_json_as_declined() -> None:
    assert stored_item_api_fields("message", "[]") is None
    with pytest.raises(json.JSONDecodeError):
        stored_item_api_fields("message", '{"role":')
