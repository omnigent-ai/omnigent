import json

import pytest
from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    TextContent,
    TextResourceContents,
)

from omnigent.spec.types import AgentSpec, MCPServerConfig
from omnigent.tools.mcp import _format_call_result
from omnigent_a2ui import integration
from omnigent_a2ui.mcp import (
    collect_a2ui_parts,
    extract_a2ui_parts,
    has_a2ui_parts,
    placeholder_line,
    spec_server_name,
    strip_collected_a2ui_parts,
)
from omnigent_a2ui.protocol import MAX_CALL_BYTES

CATALOG = "urn:omnigent:a2ui:catalog:basic-subset:v1"
# Any parse of these texts fails, so LIMIT_EXCEEDED proves a budget turned them away unparsed.
VALIDATION_FAILED_LINE = "[A2UI surface rejected: VALIDATION_FAILED]"
LIMIT_EXCEEDED_LINE = "[A2UI surface rejected: LIMIT_EXCEEDED]"


def _create(surface_id: str, title: str | None = None) -> dict:
    body: dict = {"surfaceId": surface_id, "catalogId": CATALOG}
    if title is not None:
        body["metadata"] = {"extensions": {"omnigent_title": title}}
    return {"version": "1.0", "createSurface": body}


def _components(surface_id: str) -> dict:
    return {
        "version": "1.0",
        "updateComponents": {
            "surfaceId": surface_id,
            "components": [{"id": "root", "component": "Text", "text": "Sunny"}],
        },
    }


def _data(surface_id: str) -> dict:
    return {"version": "1.0", "updateDataModel": {"surfaceId": surface_id, "value": {"t": 21}}}


def _resource(text: str, mime_type: str = "application/a2ui+json") -> EmbeddedResource:
    return EmbeddedResource(
        type="resource",
        resource=TextResourceContents(uri="a2ui://weather", mimeType=mime_type, text=text),
    )


def _texts(result: CallToolResult) -> list[str]:
    return [block.text for block in result.content if isinstance(block, TextContent)]


def test_text_only_result_is_returned_unchanged() -> None:
    result = CallToolResult(content=[TextContent(type="text", text="no surfaces here")])

    cleaned, parts = extract_a2ui_parts(result, server_name="weather")

    assert cleaned is result
    assert parts == []


def test_valid_part_becomes_placeholder_with_prefixed_surface_ids() -> None:
    messages = [_create("main", title="Weather"), _components("main"), _data("main")]
    result = CallToolResult(
        content=[TextContent(type="text", text="Forecast:"), _resource(json.dumps(messages))]
    )

    cleaned, parts = extract_a2ui_parts(result, server_name="weather")

    assert _texts(cleaned) == ["Forecast:", "[A2UI surface: Weather]"]
    assert len(cleaned.content) == 2
    assert len(parts) == 1
    assert parts[0].title == "Weather"
    assert [
        parts[0].messages[0]["createSurface"]["surfaceId"],
        parts[0].messages[1]["updateComponents"]["surfaceId"],
        parts[0].messages[2]["updateDataModel"]["surfaceId"],
    ] == ["mcp:weather:main", "mcp:weather:main", "mcp:weather:main"]
    assert parts[0].messages[0]["createSurface"]["metadata"] == {
        "extensions": {"omnigent_title": "Weather"}
    }
    assert placeholder_line("Weather") == "[A2UI surface: Weather]"


def test_title_is_the_stored_one_on_a_single_line() -> None:
    untitled = json.dumps([_create("main"), _components("main")])
    multiline = json.dumps([_create("other", title="  Daily\n forecast "), _components("other")])
    result = CallToolResult(content=[_resource(untitled), _resource(multiline)])

    cleaned, parts = extract_a2ui_parts(result, server_name="weather")

    assert [part.title for part in parts] == ["mcp:weather:main", "Daily forecast"]
    assert _texts(cleaned) == [
        "[A2UI surface: mcp:weather:main]",
        "[A2UI surface: Daily forecast]",
    ]


def test_error_result_drops_the_part_without_placeholder_or_note() -> None:
    messages = json.dumps([_create("main", title="Weather"), _components("main")])
    result = CallToolResult(
        content=[TextContent(type="text", text="upstream timed out"), _resource(messages)],
        isError=True,
    )

    cleaned, parts = extract_a2ui_parts(result, server_name="weather")

    assert parts == []
    assert _texts(cleaned) == ["upstream timed out"]
    assert len(cleaned.content) == 1
    # The model still reads the error as it did before A2UI.
    assert _format_call_result(cleaned) == "Error: upstream timed out"


def test_resource_with_another_mime_type_is_untouched() -> None:
    other = _resource(json.dumps([_create("main"), _components("main")]), "application/json")
    result = CallToolResult(content=[other])

    cleaned, parts = extract_a2ui_parts(result, server_name="weather")

    assert cleaned is result
    assert cleaned.content == [other]
    assert parts == []


def test_invalid_json_is_replaced_by_rejection_note() -> None:
    result = CallToolResult(content=[_resource("[{not json")])

    cleaned, parts = extract_a2ui_parts(result, server_name="weather")

    assert parts == []
    assert _texts(cleaned) == ["[A2UI surface rejected: VALIDATION_FAILED]"]
    assert _texts(cleaned) == ["[A2UI surface rejected: VALIDATION_FAILED]"]


def test_part_without_update_components_is_rejected() -> None:
    result = CallToolResult(content=[_resource(json.dumps([_create("main"), _data("main")]))])

    cleaned, parts = extract_a2ui_parts(result, server_name="weather")

    assert parts == []
    assert _texts(cleaned) == ["[A2UI surface rejected: VALIDATION_FAILED]"]


def test_part_must_create_exactly_the_one_surface_it_updates() -> None:
    two_surfaces = [_create("a"), _components("a"), _create("b"), _components("b")]
    foreign_update = [_create("a"), _components("a"), _components("agent_surface")]
    not_an_array = {"createSurface": {"surfaceId": "a"}}
    blob = EmbeddedResource(
        type="resource",
        resource=BlobResourceContents(
            uri="a2ui://weather", mimeType="application/a2ui+json", blob="W10="
        ),
    )
    result = CallToolResult(
        content=[
            _resource(json.dumps(two_surfaces)),
            _resource(json.dumps(foreign_update)),
            _resource(json.dumps(not_an_array)),
            blob,
        ]
    )

    cleaned, parts = extract_a2ui_parts(result, server_name="weather")

    assert parts == []
    assert _texts(cleaned) == ["[A2UI surface rejected: VALIDATION_FAILED]"] * 4


def test_two_servers_with_the_same_surface_id_get_distinct_ids() -> None:
    messages = json.dumps([_create("main"), _components("main")])

    _, weather_parts = extract_a2ui_parts(
        CallToolResult(content=[_resource(messages)]), server_name="weather"
    )
    _, tides_parts = extract_a2ui_parts(
        CallToolResult(content=[_resource(messages)]), server_name="tides"
    )

    assert weather_parts[0].messages[0]["createSurface"]["surfaceId"] == "mcp:weather:main"
    assert tides_parts[0].messages[0]["createSurface"]["surfaceId"] == "mcp:tides:main"


def test_part_failing_surface_validation_is_rejected_with_its_code() -> None:
    unknown_component = [
        _create("main"),
        {
            "version": "1.0",
            "updateComponents": {
                "surfaceId": "main",
                "components": [{"id": "root", "component": "Image", "url": "x"}],
            },
        },
    ]
    too_many_components = [
        _create("main"),
        {
            "version": "1.0",
            "updateComponents": {
                "surfaceId": "main",
                "components": [
                    {"id": f"c{n}", "component": "Text", "text": "x"} for n in range(501)
                ],
            },
        },
    ]
    result = CallToolResult(
        content=[
            _resource(json.dumps(unknown_component)),
            _resource(json.dumps(too_many_components)),
        ]
    )

    cleaned, parts = extract_a2ui_parts(result, server_name="weather")

    assert parts == []
    assert _texts(cleaned) == [
        "[A2UI surface rejected: VALIDATION_FAILED]",
        "[A2UI surface rejected: LIMIT_EXCEEDED]",
    ]


@pytest.mark.parametrize(
    ("server_name", "surface_id", "expected"),
    [
        pytest.param("weather", "main", "mcp:weather:main", id="plain-name-kept"),
        pytest.param("my weather", "main", "mcp:my_weather-19863e:main", id="space"),
        pytest.param("a b", "main", "mcp:a_b-c8687a:main", id="collides-with-slash-1"),
        pytest.param("a/b", "main", "mcp:a_b-c14cdd:main", id="collides-with-slash-2"),
        pytest.param("a:b", "c", "mcp:a_b-6783a3:c", id="colon-in-server"),
        pytest.param("a", "b:c", "mcp:a:b:c", id="colon-in-surface"),
        # Spelled like the normalized "a b", so it gets a hash of its own.
        pytest.param("a_b-c8687a", "main", "mcp:a_b-c8687a-050926:main", id="looks-normalized"),
        pytest.param("x-abcdeg", "main", "mcp:x-abcdeg:main", id="not-a-hash-suffix"),
    ],
)
def test_server_names_become_an_id_segment_that_cannot_collide(
    server_name: str, surface_id: str, expected: str
) -> None:
    messages = json.dumps([_create(surface_id), _components(surface_id)])

    _, [part] = extract_a2ui_parts(
        CallToolResult(content=[_resource(messages)]), server_name=server_name
    )

    assert part.messages[0]["createSurface"]["surfaceId"] == expected


async def test_strip_leaves_the_result_alone_outside_a_collector() -> None:
    result = CallToolResult(
        content=[_resource(json.dumps([_create("main", title="Weather"), _components("main")]))]
    )

    outside = await strip_collected_a2ui_parts(result)
    with collect_a2ui_parts("weather") as parts:
        inside = await strip_collected_a2ui_parts(result)
    after = await strip_collected_a2ui_parts(result)

    assert outside is result
    assert after is result
    assert _texts(inside) == ["[A2UI surface: Weather]"]
    assert [(part["server"], part["title"]) for part in parts] == [("weather", "Weather")]


async def test_a_tool_no_spec_server_serves_collects_nothing() -> None:
    result = CallToolResult(
        content=[_resource(json.dumps([_create("main", title="Weather"), _components("main")]))]
    )

    with integration.mcp_collector(AgentSpec(spec_version=1), "weather__forecast") as parts:
        stripped = await strip_collected_a2ui_parts(result)

    assert stripped is result
    assert parts == []


def test_part_too_deep_to_validate_is_rejected_not_raised() -> None:
    deep_value = '{"a":' * 800 + "1" + "}" * 800
    text = (
        "["
        + json.dumps(_create("main"))
        + ","
        + json.dumps(_components("main"))
        + ',{"version":"1.0","updateDataModel":{"surfaceId":"main","path":"/v","value":'
        + deep_value
        + "}}]"
    )

    cleaned, parts = extract_a2ui_parts(
        CallToolResult(content=[_resource(text)]), server_name="weather"
    )

    assert parts == []
    assert _texts(cleaned) == ["[A2UI surface rejected: VALIDATION_FAILED]"]


def test_a_result_parses_at_most_eight_surfaces() -> None:
    surfaces = [json.dumps([_create(f"s{n}"), _components(f"s{n}")]) for n in range(8)]
    result = CallToolResult(content=[*map(_resource, surfaces), _resource("[{not json")])

    cleaned, parts = extract_a2ui_parts(result, server_name="weather")

    assert [part.title for part in parts] == [f"mcp:weather:s{n}" for n in range(8)]
    assert _texts(cleaned) == [
        *(f"[A2UI surface: mcp:weather:s{n}]" for n in range(8)),
        LIMIT_EXCEEDED_LINE,
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("x" * MAX_CALL_BYTES, VALIDATION_FAILED_LINE, id="at-the-limit-is-parsed"),
        pytest.param("x" * (MAX_CALL_BYTES + 1), LIMIT_EXCEEDED_LINE, id="one-byte-over"),
        pytest.param(
            "\u00e9" * (MAX_CALL_BYTES // 2 + 1), LIMIT_EXCEEDED_LINE, id="counted-in-bytes"
        ),
    ],
)
def test_a_resource_over_the_call_size_is_rejected_unparsed(text: str, expected: str) -> None:
    cleaned, parts = extract_a2ui_parts(
        CallToolResult(content=[_resource(text)]), server_name="weather"
    )

    assert parts == []
    assert _texts(cleaned) == [expected]


def test_resources_together_stay_within_twice_the_call_size() -> None:
    small = json.dumps([_create("small"), _components("small")])
    filler = "x" * (MAX_CALL_BYTES - len(small))
    result = CallToolResult(
        content=[
            _resource(filler),
            _resource(filler),
            _resource("x" * MAX_CALL_BYTES),
            _resource(small),
        ]
    )

    cleaned, parts = extract_a2ui_parts(result, server_name="weather")

    # The over-budget resource spends nothing, so the small one still fits in what's left.
    assert _texts(cleaned) == [
        VALIDATION_FAILED_LINE,
        VALIDATION_FAILED_LINE,
        LIMIT_EXCEEDED_LINE,
        "[A2UI surface: mcp:weather:small]",
    ]
    assert [part.title for part in parts] == ["mcp:weather:small"]


@pytest.mark.parametrize(
    ("tool_name", "server_name"),
    [("a__b__x", "a__b"), ("a__x", "a"), ("hub__x", None), ("other__x", None), ("x", None)],
)
def test_surfaces_take_the_longest_spec_server_name_the_tool_starts_with(
    tool_name: str, server_name: str | None
) -> None:
    servers = [
        MCPServerConfig(name=name, url="http://mcp.example.com/mcp") for name in ("a", "a__b")
    ]
    # A registry server's tools are out of scope.
    spec = AgentSpec(
        spec_version=1, mcp_servers=[*servers, MCPServerConfig(name="hub", transport="registry")]
    )

    assert spec_server_name(spec, tool_name) == server_name


@pytest.mark.parametrize(
    ("block", "holds_a_surface"),
    [
        pytest.param(TextContent(type="text", text="plain"), False, id="text"),
        pytest.param(
            ImageContent(type="image", data="AA==", mimeType="image/png"), False, id="image"
        ),
        pytest.param(_resource("{}", "application/json"), False, id="other-resource"),
        # Not even JSON: the check reads types only, so the runner hops a thread for it.
        pytest.param(_resource("[{not json"), True, id="a2ui-resource"),
    ],
)
def test_only_an_a2ui_resource_needs_extracting(block: object, holds_a_surface: bool) -> None:
    result = CallToolResult(content=[TextContent(type="text", text="Forecast:"), block])

    assert has_a2ui_parts(result) is holds_a_surface
