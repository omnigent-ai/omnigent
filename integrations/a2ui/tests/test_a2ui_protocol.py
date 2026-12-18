import contextlib
import copy
import hashlib
import itertools
import json
import string
import time
import tracemalloc
from pathlib import Path

import pytest

from omnigent_a2ui.catalog_schema import SCHEMAS_DIR
from omnigent_a2ui.protocol import (
    CATALOG_ID,
    MAX_ACTIVE_SURFACES_PER_SESSION,
    MAX_ARRAY_INDEX,
    MAX_BATCH_FUNCTION_CALLS,
    MAX_CALL_BYTES,
    MAX_CALL_COMPONENTS,
    MAX_CHILDREN,
    MAX_DATA_MODEL_BYTES,
    MAX_EXPANDED_COMPONENTS,
    MAX_FUNCTION_CALL_DEPTH,
    MAX_INSTANCE_MUTATIONS,
    MAX_NESTING_DEPTH,
    MAX_POINTER_SEGMENTS,
    MAX_TEMPLATE_PATH_LENGTH,
    MAX_TITLE_LENGTH,
    A2uiValidationError,
    SurfaceState,
    apply_batch,
    build_component_index,
    message_target,
    surface_state_from_json,
    surface_state_to_json,
    surface_title,
)

# web_core 0.16.1's src/v1_0/schemas/catalogs/basic/catalog.json and
# src/v1_0/schemas/common_types.json; the web client pins the same digests.
VENDORED_SCHEMA_SHA256 = {
    "basic_catalog_v1.json": "6db6dcb0e21403c996db708023960d14c5c114c82763c3a1dcedc16adb79269e",
    "common_types_v1.json": "f6af09717926133df99d7c5f42e1bfa309bc648617f6655984eb284640788712",
}


def _create(sid="s1", **extra):
    return {
        "version": "1.0",
        "createSurface": {"surfaceId": sid, "catalogId": CATALOG_ID, **extra},
    }


def _components(sid, comps):
    return {"version": "1.0", "updateComponents": {"surfaceId": sid, "components": comps}}


FORM = [
    {"id": "root", "component": "Column", "children": ["name", "submit"]},
    {"id": "name", "component": "TextField", "label": "Name", "value": {"@path": "/name"}},
    {
        "id": "submit",
        "component": "Button",
        "child": "submit_label",
        "action": {
            "event": {"name": "submit", "context": {"name": {"@path": "/name"}, "kind": "booking"}}
        },
    },
    {"id": "submit_label", "component": "Text", "text": "Submit"},
]


def test_create_then_components_builds_state():
    states = apply_batch([_create(), _components("s1", FORM)], {})
    assert set(states["s1"].components) == {"root", "name", "submit", "submit_label"}


def test_updates_before_create_rejected():
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_components("s1", FORM)], {})
    assert err.value.code == "VALIDATION_FAILED" and err.value.path == "/0"


def test_unknown_component_rejected():
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), _components("s1", [{"id": "root", "component": "Image"}])], {})
    assert err.value.code == "VALIDATION_FAILED"
    assert err.value.path == "/1/updateComponents/components/0"


def test_wrong_catalog_rejected():
    msg = {"version": "1.0", "createSurface": {"surfaceId": "s1", "catalogId": "urn:other"}}
    with pytest.raises(A2uiValidationError):
        apply_batch([msg], {})


def test_progressive_unresolved_children_allowed():
    states = apply_batch(
        [
            _create(),
            _components("s1", [{"id": "root", "component": "Column", "children": ["later"]}]),
        ],
        {},
    )
    assert build_component_index(states["s1"]).root_resolved is True  # root itself exists


def test_cycle_rejected():
    comps = [
        {"id": "root", "component": "Column", "children": ["a"]},
        {"id": "a", "component": "Column", "children": ["root"]},
    ]
    with pytest.raises(A2uiValidationError):
        apply_batch([_create(), _components("s1", comps)], {})


def test_call_component_limit():
    comps = [{"id": f"t{i}", "component": "Text", "text": "x"} for i in range(501)]
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), _components("s1", comps)], {})
    assert err.value.code == "LIMIT_EXCEEDED"


def test_data_model_update_and_limit():
    msg = {
        "version": "1.0",
        "updateDataModel": {"surfaceId": "s1", "path": "/name", "value": "Ada"},
    }
    states = apply_batch([_create(), msg], {})
    assert states["s1"].data_model == {"name": "Ada"}
    big = {
        "version": "1.0",
        "updateDataModel": {"surfaceId": "s1", "path": "/", "value": {"x": "y" * 12_300}},
    }
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([big], states)
    assert err.value.code == "LIMIT_EXCEEDED"


def test_data_model_limit_counts_utf8_bytes():
    # 5,000 two-byte characters fit 12 KiB as UTF-8, though not as escaped ASCII.
    fits = {
        "version": "1.0",
        "updateDataModel": {"surfaceId": "s1", "path": "/", "value": {"x": "é" * 5_000}},
    }
    assert apply_batch([_create(), fits], {})["s1"].data_model == {"x": "é" * 5_000}
    over = {
        "version": "1.0",
        "updateDataModel": {"surfaceId": "s1", "path": "/", "value": {"x": "é" * 6_200}},
    }
    with pytest.raises(A2uiValidationError):
        apply_batch([_create(), over], {})


def test_index_records_action_and_reachability():
    index = build_component_index(apply_batch([_create(), _components("s1", FORM)], {})["s1"])
    action = index.actions["submit"]
    assert action.name == "submit" and action.context_types == {"name": "any"}
    assert action.fixed_values == {"kind": "booking"}
    assert index.has_reachable_unconditional_button() is True


def test_templated_button_not_unconditional():
    comps = [
        {"id": "root", "component": "List", "children": {"componentId": "row", "path": "/items"}},
        {"id": "row", "component": "Button", "child": "l", "action": {"event": {"name": "pick"}}},
        {"id": "l", "component": "Text", "text": "Pick"},
    ]
    index = build_component_index(apply_batch([_create(), _components("s1", comps)], {})["s1"])
    assert index.actions["row"].templated is True
    assert index.has_reachable_unconditional_button() is False


def test_open_url_function_rejected():
    comps = [
        {
            "id": "root",
            "component": "Button",
            "child": "l",
            "action": {
                "functionCall": {"@call": "openUrl", "args": {"url": "https://example.com"}}
            },
        },
        {"id": "l", "component": "Text", "text": "Go"},
    ]
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), _components("s1", comps)], {})

    assert err.value.path == "/1/updateComponents/components/0/action/functionCall/@call"
    assert "'openUrl' is not in the catalog" in err.value.message


def test_recreating_live_surface_rejected():
    states = apply_batch([_create()], {})
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create()], states)
    assert err.value.code == "VALIDATION_FAILED" and err.value.surface_id == "s1"


def test_delete_surface_message_rejected():
    msg = {"version": "1.0", "deleteSurface": {"surfaceId": "s1"}}
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([msg], {})
    assert err.value.path == "/0"


def test_theme_rejected():
    with pytest.raises(A2uiValidationError):
        apply_batch([_create(theme={"primaryColor": "#000"})], {})


def test_nesting_past_max_depth_rejected():
    chain = [
        {"id": "root" if i == 0 else f"c{i}", "component": "Column", "children": [f"c{i + 1}"]}
        for i in range(MAX_NESTING_DEPTH + 1)
    ]
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), _components("s1", chain)], {})
    assert err.value.code == "VALIDATION_FAILED"


def test_shared_child_is_not_a_cycle():
    comps = [
        {"id": "root", "component": "Row", "children": ["a", "b"]},
        {"id": "a", "component": "Card", "child": "label"},
        {"id": "b", "component": "Card", "child": "label"},
        {"id": "label", "component": "Text", "text": "same"},
    ]
    apply_batch([_create(), _components("s1", comps)], {})


def test_inline_create_components_and_data_model():
    states = apply_batch([_create(components=FORM, dataModel={"name": "Ada"})], {})
    assert "submit" in states["s1"].components
    assert states["s1"].data_model == {"name": "Ada"}


def test_data_model_pointer_escapes_and_null_delete():
    states = apply_batch([_create(dataModel={"a/b": {"c~d": 1}, "gone": 2})], {})
    msgs = [
        {
            "version": "1.0",
            "updateDataModel": {"surfaceId": "s1", "path": "/a~1b/c~0d", "value": 3},
        },
        {"version": "1.0", "updateDataModel": {"surfaceId": "s1", "path": "/gone", "value": None}},
    ]
    states = apply_batch(msgs, states)
    assert states["s1"].data_model == {"a/b": {"c~d": 3}}


def test_instance_mutation_limit():
    state = SurfaceState(
        surface_id="s1",
        components={},
        data_model={},
        mutation_count=MAX_INSTANCE_MUTATIONS,
        total_bytes=0,
    )
    msg = _components("s1", [{"id": "root", "component": "Text", "text": "x"}])
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([msg], {"s1": state})
    assert err.value.code == "LIMIT_EXCEEDED"
    assert err.value.message == "surface limit reached; recreate the surface"


def test_mutation_count_increments_once_per_surface():
    states = apply_batch([_create(), _components("s1", FORM), _create("s2")], {})
    assert states["s1"].mutation_count == 1 and states["s2"].mutation_count == 1


def test_failed_batch_leaves_input_states_untouched():
    states = apply_batch([_create()], {})
    bad = [_components("s1", FORM), _components("s1", [{"id": "x", "component": "Image"}])]
    with pytest.raises(A2uiValidationError):
        apply_batch(bad, states)
    assert states["s1"].components == {} and states["s1"].mutation_count == 1


def test_state_json_round_trip():
    state = apply_batch([_create(), _components("s1", FORM)], {})["s1"]
    assert surface_state_from_json(surface_state_to_json(state)) == state


@pytest.mark.parametrize("surface_id", ["", "has space", "slash/id", "é", "x" * 129])
def test_surface_id_format_rejected(surface_id):
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(surface_id)], {})
    assert err.value.code == "VALIDATION_FAILED"
    assert err.value.path == "/0/createSurface/surfaceId"


@pytest.mark.parametrize("surface_id", ["booking", "a.b-c_d:e", "mcp:server:form", "x" * 128])
def test_surface_id_format_accepted(surface_id):
    assert surface_id in apply_batch([_create(surface_id)], {})


def test_overlong_component_id_rejected():
    comps = [{"id": "x" * 129, "component": "Text", "text": "hi"}]
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), _components("s1", comps)], {})
    assert err.value.code == "VALIDATION_FAILED"
    assert err.value.path == "/1/updateComponents/components/0"


def test_overlong_action_event_name_rejected():
    comps = [
        {
            "id": "root",
            "component": "Button",
            "child": "l",
            "action": {"event": {"name": "n" * 129}},
        },
        {"id": "l", "component": "Text", "text": "Go"},
    ]
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), _components("s1", comps)], {})
    assert err.value.code == "VALIDATION_FAILED"
    assert err.value.path == "/1/updateComponents/components/0/action/event/name"


def test_ids_and_event_names_of_128_characters_fit():
    comps = [
        {"id": "root", "component": "Column", "children": ["b" * 128]},
        {
            "id": "b" * 128,
            "component": "Button",
            "child": "l",
            "action": {"event": {"name": "n" * 128}},
        },
        {"id": "l", "component": "Text", "text": "Go"},
    ]
    index = build_component_index(apply_batch([_create(), _components("s1", comps)], {})["s1"])
    assert index.actions["b" * 128].name == "n" * 128


@pytest.mark.parametrize("component_id", ["submit-label", "1abc", "has space", ""])
def test_component_ids_must_be_identifiers(component_id):
    comps = [
        {"id": "root", "component": "Text", "text": "ok"},
        {"id": component_id, "component": "Text", "text": "x"},
    ]
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), _components("s1", comps)], {})
    assert err.value.code == "VALIDATION_FAILED"
    assert err.value.path == "/1/updateComponents/components/1/id"


@pytest.mark.parametrize("component_id", ["submitLabel", "submit_label", "_x", "é_ok"])
def test_identifier_component_ids_accepted(component_id):
    comps = [{"id": component_id, "component": "Text", "text": "x"}]
    assert component_id in apply_batch([_create(), _components("s1", comps)], {})["s1"].components


@pytest.mark.parametrize(
    ("component", "path"),
    [
        ({"id": "root", "component": "Card", "child": "bad-child"}, "/child"),
        ({"id": "root", "component": "Column", "children": ["ok", "bad-child"]}, "/children/1"),
        (
            {
                "id": "root",
                "component": "List",
                "children": {"componentId": "9row", "path": "/items"},
            },
            "/children/componentId",
        ),
        (
            {"id": "root", "component": "Tabs", "tabs": [{"title": "A", "child": "bad-tab"}]},
            "/tabs/0/child",
        ),
    ],
    ids=["child", "children", "template", "tabs"],
)
def test_child_references_must_be_identifiers(component, path):
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), _components("s1", [component])], {})
    assert err.value.code == "VALIDATION_FAILED"
    assert err.value.path == f"/1/updateComponents/components/0{path}"


def _nested(depth):
    value = "leaf"
    for _ in range(depth):
        value = [value]
    return value


def test_deeply_nested_values_are_rejected_without_recursing():
    msg = {
        "version": "1.0",
        "updateDataModel": {"surfaceId": "s1", "path": "/v", "value": _nested(600)},
    }
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), msg], {})
    assert err.value.code == "VALIDATION_FAILED" and err.value.path == "/1"


def test_values_nested_within_the_cap_are_accepted():
    msg = {
        "version": "1.0",
        "updateDataModel": {"surfaceId": "s1", "path": "/v", "value": _nested(40)},
    }
    assert apply_batch([_create(), msg], {})["s1"].data_model["v"] == _nested(40)


def test_an_empty_batch_is_rejected():
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([], {})
    assert err.value.code == "VALIDATION_FAILED"


def test_the_title_comes_from_the_omnigent_title_extension():
    messages = [_create(metadata={"extensions": {"omnigent_title": "  Booking  "}})]

    apply_batch(messages, {})

    assert surface_title(messages, "s1") == "Booking"
    assert surface_title([_create(metadata={"extensions": {}})], "s1") == "s1"
    # One line, as the transcript and the MCP placeholder show it.
    multiline = [_create(metadata={"extensions": {"omnigent_title": "  Daily\n forecast "}})]
    assert surface_title(multiline, "s1") == "Daily forecast"


@pytest.mark.parametrize(
    ("metadata", "path"),
    [
        ({"title": "Booking"}, "/0/createSurface/metadata/title"),
        ({"extensions": {"bad-key": 1}}, "/0/createSurface/metadata/extensions/bad-key"),
        (
            {"extensions": {"omnigent_title": 7}},
            "/0/createSurface/metadata/extensions/omnigent_title",
        ),
        (
            {"extensions": {"omnigent_title": "t" * (MAX_TITLE_LENGTH + 1)}},
            "/0/createSurface/metadata/extensions/omnigent_title",
        ),
        ({"extensions": []}, "/0/createSurface/metadata/extensions"),
        ([], "/0/createSurface/metadata"),
    ],
)
def test_metadata_outside_the_renderer_schema_is_rejected(metadata, path):
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(metadata=metadata)], {})
    assert (err.value.code, err.value.path) == ("VALIDATION_FAILED", path)


def test_a_title_of_the_maximum_length_and_other_extensions_are_accepted():
    title = "t" * MAX_TITLE_LENGTH
    messages = [_create(metadata={"extensions": {"omnigent_title": title, "x_note": {"a": 1}}})]

    apply_batch(messages, {})

    assert surface_title(messages, "s1") == title


def _update(sid, path, value):
    return {"version": "1.0", "updateDataModel": {"surfaceId": sid, "path": path, "value": value}}


def test_a_pointer_of_more_than_64_segments_is_rejected():
    pointer = "/k" * (MAX_POINTER_SEGMENTS + 1)

    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), _update("s1", pointer, 1)], {})

    assert (err.value.code, err.value.path) == ("VALIDATION_FAILED", "/1/updateDataModel/path")


def test_a_pointer_of_64_segments_is_accepted():
    states = apply_batch([_create(), _update("s1", "/k" * MAX_POINTER_SEGMENTS, 1)], {})

    assert states["s1"].data_model["k"]["k"] is not None


def test_an_update_that_nests_the_model_too_deep_is_rejected():
    # Each part is within the caps; the model they build together is not.
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), _update("s1", "/k" * 60, _nested(10))], {})

    assert (err.value.code, err.value.path) == ("VALIDATION_FAILED", "/1/updateDataModel")


CONFORMANCE = json.loads(
    (Path(__file__).parent / "fixtures" / "data_model_conformance.json").read_text()
)["cases"]


@pytest.mark.parametrize("case", CONFORMANCE, ids=[case["name"] for case in CONFORMANCE])
def test_data_model_updates_match_the_renderer(case):
    states = {"s1": SurfaceState("s1", {}, copy.deepcopy(case["model"]), 1, 0)}
    update = _update("s1", case["path"], case["value"])

    if case["expected"].get("error"):
        with pytest.raises(A2uiValidationError) as err:
            apply_batch([update], states)
        assert (err.value.code, err.value.path) == (
            "VALIDATION_FAILED",
            "/0/updateDataModel/path",
        )
    else:
        assert apply_batch([update], states)["s1"].data_model == case["expected"]["model"]


@pytest.mark.parametrize("path", ["/items/-", "/items/x", "/items/-/a"])
def test_removing_through_an_array_with_a_non_index_is_rejected(path):
    states = {"s1": SurfaceState("s1", {}, {"items": ["a"]}, 1, 0)}

    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_update("s1", path, None)], states)

    assert err.value.path == "/0/updateDataModel/path"


@pytest.mark.parametrize("path", ["/a~2", "/a~"])
def test_a_tilde_must_escape_0_or_1(path):
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), _update("s1", path, 1)], {})

    assert err.value.path == "/1/updateDataModel/path"


def test_create_drops_top_level_nulls_and_rejects_forbidden_keys():
    created = apply_batch([_create(dataModel={"a": None, "b": {"c": None}})], {})
    assert created["s1"].data_model == {"b": {"c": None}}

    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(dataModel={"constructor": 1})], {})
    assert err.value.path == "/0/createSurface/dataModel/constructor"


def _rows_surface(rows, per_row):
    """A List drawing ``per_row`` Text instances for each of ``rows`` items."""
    labels = [f"t{index}" for index in range(per_row - 1)]
    components = [
        {"id": "root", "component": "List", "children": {"componentId": "row", "path": "/items"}},
        {"id": "row", "component": "Column", "children": labels},
        *({"id": label, "component": "Text", "text": "x"} for label in labels),
    ]
    return [_create(dataModel={"items": list(range(rows))}), _components("s1", components)]


def test_template_children_count_once_per_row():
    apply_batch(_rows_surface(rows=199, per_row=10), {})  # 1 + 199 * 10 instances

    with pytest.raises(A2uiValidationError) as err:
        apply_batch(_rows_surface(rows=200, per_row=10), {})  # 1 + 200 * 10

    assert (err.value.code, err.value.surface_id) == ("LIMIT_EXCEEDED", "s1")


def test_a_shared_child_counts_once_per_reference():
    root = {"id": "root", "component": "Column", "children": ["t"] * MAX_EXPANDED_COMPONENTS}
    text = {"id": "t", "component": "Text", "text": "x"}

    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), _components("s1", [root, text])], {})

    assert err.value.code == "LIMIT_EXCEEDED"
    root["children"] = ["t"] * (MAX_EXPANDED_COMPONENTS - 1)
    apply_batch([_create(), _components("s1", [root, text])], {})


def test_growing_the_list_past_the_budget_is_rejected():
    states = apply_batch(_rows_surface(rows=100, per_row=10), {})

    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_update("s1", "/items", list(range(200)))], states)

    assert err.value.code == "LIMIT_EXCEEDED"


def test_a_nested_relative_template_counts_each_rows_own_list():
    components = [
        {"id": "root", "component": "List", "children": {"componentId": "group", "path": "/g"}},
        {"id": "group", "component": "List", "children": {"componentId": "cell", "path": "c"}},
        {"id": "cell", "component": "Text", "text": "x"},
    ]
    small = {"g": [{"c": list(range(10))}] * 3}  # 1 + 3 * (1 + 10)
    big = {"g": [{"c": list(range(199))}] * 10}  # 1 + 10 * (1 + 199)

    apply_batch([_create(dataModel=small), _components("s1", components)], {})
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(dataModel=big), _components("s1", components)], {})
    assert err.value.code == "LIMIT_EXCEEDED"


@pytest.mark.parametrize("key", ["theme", "title", "surfaceID", "extensions"])
def test_create_surface_keys_outside_the_renderer_schema_are_rejected(key):
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(**{key: 1})], {})
    assert (err.value.code, err.value.path) == ("VALIDATION_FAILED", f"/0/createSurface/{key}")


def test_every_create_surface_key_in_the_renderer_schema_is_accepted():
    create = _create(
        sendDataModel=False,
        components=FORM,
        dataModel={"name": ""},
        metadata={"extensions": {"omnigent_title": "Form"}},
    )
    assert set(create["createSurface"]) == {
        "surfaceId", "catalogId", "sendDataModel", "components", "dataModel", "metadata",
    }  # fmt: skip

    apply_batch([create], {})


@pytest.mark.parametrize("key", ["dataModel", "metadata", "a/b"])
def test_update_components_keys_outside_the_renderer_schema_are_rejected(key):
    message = _components("s1", FORM)
    message["updateComponents"][key] = {}

    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), message], {})

    pointer = key.replace("/", "~1")
    assert (err.value.code, err.value.path) == (
        "VALIDATION_FAILED",
        f"/1/updateComponents/{pointer}",
    )


@pytest.mark.parametrize("key", ["components", "op", "values"])
def test_update_data_model_keys_outside_the_renderer_schema_are_rejected(key):
    message = _update("s1", "/name", "Ada")
    message["updateDataModel"][key] = 1

    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), message], {})

    assert (err.value.code, err.value.path) == ("VALIDATION_FAILED", f"/1/updateDataModel/{key}")


@pytest.mark.parametrize("key", ["id", "surfaceId", "Version"])
def test_message_envelope_keys_outside_the_renderer_schema_are_rejected(key):
    message = {**_create(), key: "x"}

    with pytest.raises(A2uiValidationError) as err:
        apply_batch([message], {})

    assert (err.value.code, err.value.path) == ("VALIDATION_FAILED", f"/0/{key}")


def test_an_update_data_model_without_a_value_is_rejected():
    message = _update("s1", "/name", "Ada")
    del message["updateDataModel"]["value"]

    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(dataModel={"name": "Grace"}), message], {})

    assert (err.value.code, err.value.path) == ("VALIDATION_FAILED", "/1/updateDataModel")


def test_an_explicit_null_value_still_deletes():
    states = apply_batch([_create(dataModel={"name": "Grace"}), _update("s1", "/name", None)], {})

    assert states["s1"].data_model == {}


@pytest.mark.parametrize("value", ["true", 1, None, {}, []])
def test_send_data_model_must_be_a_boolean(value):
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(sendDataModel=value)], {})

    assert (err.value.code, err.value.path) == (
        "VALIDATION_FAILED",
        "/0/createSurface/sendDataModel",
    )


@pytest.mark.parametrize("value", [True, False])
def test_a_boolean_send_data_model_is_accepted(value):
    apply_batch([_create(sendDataModel=value)], {})


def test_the_vendored_catalog_schemas_are_pinned():
    digests = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(SCHEMAS_DIR.glob("*.json"))
    }

    assert digests == VENDORED_SCHEMA_SHA256


FIXTURES = Path(__file__).parent / "fixtures"
PARITY = json.loads((FIXTURES / "renderer_parity.json").read_text())["cases"]


@pytest.mark.parametrize("case", PARITY, ids=[case["name"] for case in PARITY])
def test_batches_get_the_renderers_verdict(case):
    if case["accepted"]:
        apply_batch(copy.deepcopy(case["messages"]), {})
    else:
        with pytest.raises(A2uiValidationError) as err:
            apply_batch(copy.deepcopy(case["messages"]), {})
        assert err.value.code == "VALIDATION_FAILED"
        assert err.value.path == case.get("path", err.value.path)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_numbers_are_rejected(value):
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(dataModel={"v": value})], {})

    assert err.value.code == "VALIDATION_FAILED"


@pytest.mark.parametrize("relative", [False, True])
def test_a_list_template_may_draw_at_most_200_rows(relative):
    inner = {"componentId": "cell", "path": "c" if relative else "/rows"}
    components = [
        {"id": "root", "component": "List", "children": {"componentId": "group", "path": "/g"}},
        {"id": "group", "component": "List", "children": inner},
        {"id": "cell", "component": "Text", "text": "x"},
    ]
    model = {"g": [{"c": [0] * 201}], "rows": [0] * 201}

    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(dataModel=model), _components("s1", components)], {})

    assert err.value.code == "LIMIT_EXCEEDED" and "201 rows" in err.value.message


def test_message_target_reads_a_valid_message_and_rejects_a_malformed_one():
    assert message_target(_components("booking", FORM)) == ("updateComponents", "booking")

    with pytest.raises(A2uiValidationError):
        message_target({"version": "1.0", "updateComponents": {"surfaceId": "bad id"}})


def _nested_calls(function, depth, leaf):
    """A value of ``depth`` calls to ``function``, each passing the next as ``value``."""
    for _ in range(depth):
        leaf = {"@call": function, "args": {"value": leaf}}
    return leaf


def _texts(texts):
    components = [
        {"id": f"t{index}", "component": "Text", "text": text} for index, text in enumerate(texts)
    ]
    root = {"id": "root", "component": "Column", "children": [c["id"] for c in components]}
    return [_create(), _components("s1", [root, *components])]


def _all_of(count, value):
    """One ``and`` call over ``count`` sibling ``not`` calls of ``value``."""
    return {
        "@call": "and",
        "args": {"values": [{"@call": "not", "args": {"value": value}}] * count},
    }


@pytest.mark.timeout(30)
def test_function_calls_may_nest_up_to_the_cap():
    states = apply_batch(_texts([_nested_calls("formatString", MAX_FUNCTION_CALL_DEPTH, "x")]), {})

    assert states["s1"].components["t0"]["text"]["@call"] == "formatString"


@pytest.mark.timeout(30)
def test_function_calls_nested_past_the_cap_are_refused():
    too_deep = _nested_calls("formatString", MAX_FUNCTION_CALL_DEPTH + 1, "x")

    with pytest.raises(A2uiValidationError) as err:
        apply_batch(_texts([too_deep]), {})

    inner = "/args/value" * MAX_FUNCTION_CALL_DEPTH
    assert (err.value.code, err.value.path) == (
        "VALIDATION_FAILED",
        f"/1/updateComponents/components/1/text{inner}",
    )


@pytest.mark.timeout(30)
def test_a_batch_may_hold_at_most_a_fixed_number_of_function_calls():
    apply_batch(_texts([_all_of(MAX_BATCH_FUNCTION_CALLS - 1, True)]), {})

    with pytest.raises(A2uiValidationError) as err:
        apply_batch(_texts([_all_of(MAX_BATCH_FUNCTION_CALLS, True)]), {})

    assert err.value.code == "VALIDATION_FAILED" and "function calls" in err.value.message


@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    "texts",
    [
        # Deep: every Text nests calls to the cap; the leaf pads the batch out.
        pytest.param(
            [_nested_calls("formatString", MAX_FUNCTION_CALL_DEPTH, "x" * 240)] * 100, id="deep"
        ),
        # Wide: one call over the rest of the batch's calls, side by side.
        pytest.param(
            [_all_of(MAX_BATCH_FUNCTION_CALLS - 1, {"@path": "/flag/abcdef"})], id="wide"
        ),
        # Over the call cap, refused before any call is validated.
        pytest.param([_all_of(1600, True)], id="over-cap"),
    ],
)
def test_a_64_kib_batch_of_function_calls_validates_in_under_a_cpu_second(texts):
    batch = _texts(texts)
    assert 48 * 1024 < len(json.dumps(batch, separators=(",", ":"))) <= MAX_CALL_BYTES

    started = time.process_time()  # unlike wall time, not inflated by a busy machine
    with contextlib.suppress(A2uiValidationError):
        apply_batch(batch, {})
    spent = time.process_time() - started

    assert spent < 1.0


def _shared(component):
    """A root Column naming ``component`` as many times as the drawing budget allows."""
    root = {
        "id": "root",
        "component": "Column",
        "children": [component["id"]] * (MAX_EXPANDED_COMPONENTS - 1),
    }
    return [root, component]


def _short_ids(count):
    """``count`` distinct three-letter component ids."""
    triples = itertools.product(string.ascii_letters, repeat=3)
    return ["".join(triple) for triple in itertools.islice(triples, count)]


def _long_template(path):
    return [
        {"id": "l", "component": "List", "children": {"componentId": "cell", "path": path}},
        {"id": "cell", "component": "Text", "text": "x"},
    ]


def _shared_children(count):
    column = {"id": "s", "component": "Column", "children": _short_ids(count)}
    return [_create(), _components("s1", _shared(column))], {}


def _shared_template(path):
    rows, cell = _long_template(path)
    return [_create(), _components("s1", [*_shared(rows), cell])], {}


def _stored_surfaces_with_a_long_template_path():
    """Every live surface holds a widely shared List whose template path is 50 KB."""
    rows, cell = _long_template("/" + "a" * 50_000)
    components = {component["id"]: component for component in [*_shared(rows), cell]}
    states = {
        f"s{index}": SurfaceState(f"s{index}", copy.deepcopy(components), {}, 1, 0)
        for index in range(MAX_ACTIVE_SURFACES_PER_SESSION)
    }
    return [_update(surface_id, "/x", 1) for surface_id in states], states


def _many_messages(message, states):
    """As many copies of ``message`` as a call holds, against ``states``."""
    count = (MAX_CALL_BYTES - 2) // (len(json.dumps(message, separators=(",", ":"))) + 1)
    return [copy.deepcopy(message) for _ in range(count)][:MAX_CALL_COMPONENTS], states


def _component_updates_on_a_large_surface():
    """One-component updates of a surface drawing nearly the most components it may."""
    texts = [f"t{index}" for index in range(MAX_EXPANDED_COMPONENTS - 10)]
    components = {"root": {"id": "root", "component": "Column", "children": texts}}
    components |= {text: {"id": text, "component": "Text", "text": "x"} for text in texts}
    state = SurfaceState("s1", components, {}, 1, 0)
    update = _components("s1", [{"id": "t0", "component": "Text", "text": "y"}])
    return _many_messages(update, {"s1": state})


def _model_updates_on_a_full_model():
    """Single-value updates of a surface whose data model is nearly at its limit."""
    model = {"a": [0] * ((MAX_DATA_MODEL_BYTES - 16) // 2)}
    state = SurfaceState(
        "s1", {"root": {"id": "root", "component": "Text", "text": "x"}}, model, 1, 0
    )
    return _many_messages(_update("s1", "/x", 1), {"s1": state})


def _updates_padding_new_arrays():
    """Updates whose every path segment indexes far past the end of a new array."""
    padded = f"/{MAX_ARRAY_INDEX}" * 60  # 148 updates this deep fill a call
    texts = {"root": {"id": "root", "component": "Text", "text": "x"}}
    messages = [_update("s1", f"/k{index}{padded}", 1) for index in range(148)]
    return messages, {"s1": SurfaceState("s1", texts, {}, 1, 0)}


@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    "build",
    [
        pytest.param(_updates_padding_new_arrays, id="padded-arrays"),
        pytest.param(_component_updates_on_a_large_surface, id="component-updates"),
        pytest.param(_model_updates_on_a_full_model, id="model-updates"),
        pytest.param(lambda: _shared_children(MAX_CHILDREN), id="shared-dangling-children"),
        pytest.param(lambda: _shared_children(9000), id="shared-children-over-the-cap"),
        pytest.param(
            lambda: _shared_template("/" + "a" * (MAX_TEMPLATE_PATH_LENGTH - 1)),
            id="shared-template-path",
        ),
        pytest.param(lambda: _shared_template("/" + "a" * 50_000), id="path-over-the-cap"),
        pytest.param(_stored_surfaces_with_a_long_template_path, id="every-stored-surface"),
    ],
)
def test_validation_costs_little_however_a_batch_is_shaped(build):
    batch, states = build()
    assert len(json.dumps(batch, separators=(",", ":"))) <= MAX_CALL_BYTES

    started = time.process_time()
    with contextlib.suppress(A2uiValidationError):
        apply_batch(batch, states)
    spent = time.process_time() - started
    assert spent < 0.25

    # Calls of different sessions validate in parallel threads, so memory adds up too.
    tracemalloc.start()
    try:
        with contextlib.suppress(A2uiValidationError):
            apply_batch(batch, states)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 32 * 1024 * 1024


def test_an_update_padding_arrays_past_any_data_model_is_refused_as_it_pads():
    states = apply_batch([_create(), _update("s1", "/rows/2000", 1)], {})  # 2000 holes fit

    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_update("s1", "/a/1000", 1), _update("s1", "/b/2000", 1)], states)

    assert (err.value.code, err.value.path) == ("LIMIT_EXCEEDED", "/1/updateDataModel/path")
    assert "3000 nulls" in err.value.message


def test_a_component_may_list_a_bounded_number_of_children():
    column = {"id": "root", "component": "Column", "children": _short_ids(MAX_CHILDREN)}
    apply_batch([_create(), _components("s1", [column])], {})

    column["children"] = _short_ids(MAX_CHILDREN + 1)
    with pytest.raises(A2uiValidationError) as err:
        apply_batch([_create(), _components("s1", [column])], {})

    assert (err.value.code, err.value.path) == (
        "LIMIT_EXCEEDED",
        "/1/updateComponents/components/0/children",
    )


def test_a_list_template_path_has_a_bounded_length():
    rows, cell = _long_template("/" + "a" * (MAX_TEMPLATE_PATH_LENGTH - 1))
    rows["id"] = "root"
    cell_batch = [_create(), _components("s1", [rows, cell])]
    apply_batch(cell_batch, {})

    rows["children"]["path"] += "a"
    with pytest.raises(A2uiValidationError) as err:
        apply_batch(cell_batch, {})

    assert (err.value.code, err.value.path) == (
        "LIMIT_EXCEEDED",
        "/1/updateComponents/components/0/children/path",
    )
