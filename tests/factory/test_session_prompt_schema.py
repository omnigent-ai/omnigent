"""Guard bounded router schema traversal and cumulative validation work."""

import pytest

from omnigent.factory.session_prompts import _schema_validation_is_bounded


def _deep_schema():
    schema = {}
    for _ in range(17):
        schema = {"items": schema}
    return schema


@pytest.mark.parametrize(
    "schema,content",
    [
        ({"unused": [None] * 2048}, {}),
        (_deep_schema(), {}),
        ({"anyOf": [{}] * 65}, {}),
        ({"description": "x" * 65537}, {}),
        (
            {
                "properties": {
                    "value": {"type": "array", "items": {"enum": [str(i) for i in range(32)]}}
                }
            },
            {"value": ["31"] * 1024},
        ),
    ],
    ids=["nodes", "depth", "branches", "text", "enum-work"],
)
def test_schema_budget_rejects_unbounded_work(schema, content):
    """Individually small enums must not multiply into unbounded validation work."""
    assert not _schema_validation_is_bounded(schema, content)


def test_schema_budget_allows_a_bounded_multiselect():
    """Repeated legitimate choices remain usable within the cumulative comparison budget."""
    schema = {"properties": {"value": {"type": "array", "items": {"enum": ["first", "last"]}}}}
    assert _schema_validation_is_bounded(schema, {"value": ["last"] * 128})
