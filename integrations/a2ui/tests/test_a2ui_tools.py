"""The schema-only ``sys_a2ui_*`` builtins and their opt-in tool group."""

from __future__ import annotations

import jsonschema
import pytest
from pydantic import BaseModel

from omnigent.spec.parser import parse_tool_groups
from omnigent.spec.types import AgentSpec
from omnigent.tools import ToolManager
from omnigent_a2ui.protocol import CATALOG_ID
from omnigent_a2ui.tools import (
    A2UI_TOOLS,
    A2uiDeleteArguments,
    A2uiRenderArguments,
    SysA2uiDeleteTool,
    SysA2uiRenderTool,
)

NAMES = {"sys_a2ui_render", "sys_a2ui_delete"}


def _registered(spec: AgentSpec) -> set[str]:
    return {schema["function"]["name"] for schema in ToolManager(spec).get_tool_schemas()}


def test_the_tools_register_only_when_the_agent_opts_in() -> None:
    assert {tool.name() for tool in A2UI_TOOLS} == NAMES
    assert not NAMES & _registered(AgentSpec(spec_version=1))
    on = AgentSpec(spec_version=1, tool_groups=parse_tool_groups({"a2ui": True}, spawn=False))
    assert _registered(on) >= NAMES


@pytest.mark.parametrize("tool", A2UI_TOOLS)
def test_schemas_are_valid_json_schema(tool: type) -> None:
    function = tool().get_schema()["function"]
    assert function["name"] == tool.name()
    jsonschema.Draft202012Validator.check_schema(function["parameters"])


_BOUNDS = ("type", "minimum", "maximum", "default", "minItems", "minLength")


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [(SysA2uiRenderTool, A2uiRenderArguments), (SysA2uiDeleteTool, A2uiDeleteArguments)],
)
def test_the_advertised_arguments_match_what_the_runner_accepts(
    tool: type, arguments: type[BaseModel]
) -> None:
    advertised = tool().get_schema()["function"]["parameters"]
    accepted = arguments.model_json_schema()

    assert set(advertised["required"]) == set(accepted["required"])
    assert advertised["properties"].keys() == accepted["properties"].keys()
    for name, field in accepted["properties"].items():
        offered = advertised["properties"][name]
        for bound in _BOUNDS:
            assert offered.get(bound) == field.get(bound), (name, bound)


def test_the_render_tool_names_its_catalog() -> None:
    assert CATALOG_ID in SysA2uiRenderTool().get_schema()["function"]["description"]
