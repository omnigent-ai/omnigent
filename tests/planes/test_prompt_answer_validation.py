"""Guard bounded answer validation before serializers traverse oversized content."""

import json

import pytest

from omnigent.planes.api import (
    PROMPT_ANSWER_CONTENT_LIMIT,
    PROMPT_ANSWER_LIST_LIMIT,
    bounded_prompt_answer_content,
)


@pytest.mark.parametrize(
    "content,reason",
    [
        ({"value": "x" * (PROMPT_ANSWER_CONTENT_LIMIT + 1)}, "Question answer is too large"),
        ({"x" * (PROMPT_ANSWER_CONTENT_LIMIT + 1): "value"}, "Question answer is too large"),
        (
            {"value": [""] * (PROMPT_ANSWER_LIST_LIMIT + 1)},
            "Question answer has too many list entries",
        ),
        ({str(i): "x" * 1024 for i in range(64)}, "Question answer is too large"),
        ({"value": "\uffff" * 6000}, "Question answer is too large"),
    ],
    ids=["string", "key", "list", "aggregate", "escaping"],
)
def test_content_bounds_reject_oversized_values(content, reason):
    """Escaping and aggregate limits must reject with the specific input refusal."""
    with pytest.raises(ValueError) as refused:
        bounded_prompt_answer_content(content)
    assert str(refused.value) == reason


def test_content_bound_accepts_exact_encoded_limit():
    """The inclusive bound counts JSON punctuation as well as text."""
    content = {"value": "x" * (PROMPT_ANSWER_CONTENT_LIMIT - len(json.dumps({"value": ""})))}
    assert bounded_prompt_answer_content(content) == content
    assert len(json.dumps(content)) == PROMPT_ANSWER_CONTENT_LIMIT
