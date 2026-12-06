"""Validation of A2UI v1.0 message batches against the basic-subset catalog.

Pure and free of I/O: :func:`apply_batch` validates a batch and applies it to
copies of the live :class:`SurfaceState` objects, and
:func:`build_component_index` derives the actions a surface declares and
whether a one-shot ``wait=true`` render has a reachable Button.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, TypeGuard

from omnigent.db.db_models import A2UI_SURFACE_ID_MAX_CHARS
from omnigent_a2ui.catalog_schema import CATALOG_ID as CATALOG_ID  # re-exported
from omnigent_a2ui.catalog_schema import ICON_NAMES as ICON_NAMES  # re-exported
from omnigent_a2ui.catalog_schema import component_error, pointer_segment

PROTOCOL_VERSION = "1.0"
CATALOG_COMPONENTS = frozenset({
    "Text", "Icon", "Row", "Column", "List", "Card", "Tabs", "Divider",
    "Button", "CheckBox", "TextField", "DateTimeInput", "ChoicePicker", "Slider",
})  # fmt: skip
# Limits (per call / per instance / per session)
# A surface's stored state, its components and data model, holds 16 KB compressed,
# so a larger call couldn't be stored anyway.
MAX_CALL_BYTES = 64 * 1024
MAX_CALL_COMPONENTS = 500
# Function calls nested through args, and per batch; far past realistic surfaces.
MAX_FUNCTION_CALL_DEPTH = 8
MAX_BATCH_FUNCTION_CALLS = 1000
MAX_INSTANCE_MUTATIONS = 200
MAX_INSTANCE_BYTES = 1024 * 1024
MAX_NESTING_DEPTH = 24
MAX_LIST_EXPANSION = 200  # resolved template rows per List
MAX_EXPANDED_COMPONENTS = 2000  # rendered instances, template rows expanded
MAX_CHILDREN = MAX_EXPANDED_COMPONENTS  # per children or tabs list; more could never be drawn
MAX_TEMPLATE_PATH_LENGTH = 1024
MAX_DATA_MODEL_BYTES = 12 * 1024
MAX_ACTIVE_SURFACES_PER_SESSION = 20
MAX_MUTATIONS_PER_MINUTE = 60  # per session
MAX_ACTION_BYTES = 12 * 1024
WAIT_HARD_CAP_S = 240.0

VALIDATION_FAILED = "VALIDATION_FAILED"
LIMIT_EXCEEDED = "LIMIT_EXCEEDED"
INSTANCE_LIMIT_MESSAGE = "surface limit reached; recreate the surface"

ROOT_COMPONENT_ID = "root"
# The registry's ``surface_id`` column width.
MAX_SURFACE_ID_LENGTH = A2UI_SURFACE_ID_MAX_CHARS
SURFACE_ID_PATTERN = re.compile(rf"[A-Za-z0-9_.:-]{{1,{MAX_SURFACE_ID_LENGTH}}}")
# Longest component id or action event name: actions store both.
MAX_NAME_LENGTH = 128
# Deepest JSON nesting a message may have; deeper values would exhaust recursion
# in copying and serializing, here and in every later batch of the session.
MAX_JSON_DEPTH = 64
# Most segments a data-model JSON Pointer may have.
MAX_POINTER_SEGMENTS = 64
# Largest array index the renderer writes; it refuses an update past it.
MAX_ARRAY_INDEX = 10_000
# The renderer accepts only UAX #31 identifiers as component ids.
_IDENTIFIER_RULE = "letters, digits and _, not starting with a digit"
# Reserved for MCP surfaces, written ``mcp:{server}:{original}``.
MCP_SURFACE_ID_PREFIX = "mcp:"
# Characters a surface id can hold, minus ":", which separates the id's segments.
_NOT_SERVER_SEGMENT = re.compile(r"[^A-Za-z0-9_.-]")
# What normalizing appends; a name already ending this way is normalized too.
_HASH_SUFFIX = re.compile(r".*-[0-9a-f]{6}")
# The surface title is a v1.0 extension; the renderer allows no other metadata key.
TITLE_EXTENSION = "omnigent_title"
MAX_TITLE_LENGTH = 200

_OPERATIONS = ("createSurface", "updateComponents", "updateDataModel")
# The keys each operation's body may have; the renderer's v1.0 schema allows no others.
_OPERATION_KEYS = {
    "createSurface": (
        "surfaceId",
        "catalogId",
        "sendDataModel",
        "components",
        "dataModel",
        "metadata",
    ),
    "updateComponents": ("surfaceId", "components"),
    "updateDataModel": ("surfaceId", "path", "value"),
}
# Pointer rules of the @a2ui/web_core DataModel, which the server matches.
_ARRAY_INDEX = re.compile(r"0|[1-9][0-9]*")
_POINTER_SEGMENT = re.compile(r"(?:[^~/]|~[01])*")
_FORBIDDEN_SEGMENTS = frozenset({"__proto__", "constructor", "prototype"})
_MISSING = object()
_NULL_BYTES = len("null,")  # the least a hole in an array adds to a data model


class A2uiValidationError(Exception):
    """A rejected batch, reported to the producer in A2UI ``error`` shape."""

    def __init__(
        self, code: str, message: str, *, surface_id: str | None = None, path: str = ""
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.surface_id = surface_id
        self.path = path

    def to_dict(self) -> dict[str, str | None]:
        return {
            "code": self.code,
            "surface_id": self.surface_id,
            "path": self.path,
            "message": self.message,
        }


@dataclass(frozen=True)
class ComponentAction:
    component_id: str
    name: str
    context_types: dict[str, str]  # key -> "string"|"number"|"boolean"|"any"
    fixed_values: dict[str, object]  # literal context values the producer set
    templated: bool  # under a List template
    conditional: bool  # rendered only via a data-driven child list


@dataclass(frozen=True)
class ComponentIndex:
    components: dict[str, dict[str, object]]  # id -> component JSON
    root_resolved: bool
    actions: dict[str, ComponentAction]  # component_id -> action

    def has_reachable_unconditional_button(self) -> bool:
        """Whether a non-templated event Button is reachable from ``root``."""
        if not self.root_resolved:
            return False
        direct, _ = _reachable_sets(self.components)
        return any(
            component_id in direct
            and self.components[component_id].get("component") == "Button"
            and not action.templated
            and not action.conditional
            for component_id, action in self.actions.items()
        )


@dataclass
class SurfaceState:
    surface_id: str
    components: dict[str, dict[str, object]]
    data_model: dict[str, object]
    mutation_count: int
    total_bytes: int


def apply_batch(messages: list[dict], states: dict[str, SurfaceState]) -> dict[str, SurfaceState]:
    """Validate and apply a batch; raise A2uiValidationError. Pure, no I/O.

    ``states`` holds the live surfaces by ``surface_id``. The result holds
    every input state plus any surface the batch created; inputs are never
    modified, so a rejected batch leaves no partial state behind.
    """
    if not isinstance(messages, list) or not messages:
        raise A2uiValidationError(VALIDATION_FAILED, "messages must be a non-empty array")
    for position, message in enumerate(messages):
        if _json_depth(message) > MAX_JSON_DEPTH:
            raise A2uiValidationError(
                VALIDATION_FAILED,
                f"message nests deeper than {MAX_JSON_DEPTH} levels",
                path=f"/{position}",
            )
    _check_call_limits(messages)
    targets = [
        _message_target(message, f"/{position}") for position, message in enumerate(messages)
    ]
    bytes_by_surface: dict[str, int] = {}
    for message, (_, surface_id) in zip(messages, targets, strict=True):
        bytes_by_surface[surface_id] = bytes_by_surface.get(surface_id, 0) + _json_size(message)

    result = {surface_id: copy.deepcopy(state) for surface_id, state in states.items()}
    touched: set[str] = set()
    # Each surface's graph and data model are checked once, after its last message
    # that changes them; these hold the path of that message.
    graph_changes: dict[str, str] = {}
    model_changes: dict[str, str] = {}
    padded: dict[str, int] = {}  # nulls each surface's arrays gained, bounded as they grow
    for position, (message, (operation, surface_id)) in enumerate(
        zip(messages, targets, strict=True)
    ):
        path = f"/{position}"
        body = message[operation]
        if operation == "createSurface":
            if surface_id in result:
                raise A2uiValidationError(
                    VALIDATION_FAILED,
                    f"surface {surface_id!r} is already open; delete it before creating it again",
                    surface_id=surface_id,
                    path=path,
                )
            _check_create(body, surface_id, path)
            result[surface_id] = SurfaceState(surface_id, {}, {}, 0, 0)
        elif surface_id not in result:
            raise A2uiValidationError(
                VALIDATION_FAILED,
                f"surface {surface_id!r} must be created with createSurface first",
                surface_id=surface_id,
                path=path,
            )
        state = result[surface_id]
        if surface_id not in touched:
            _charge_instance(state, bytes_by_surface[surface_id], path)
            touched.add(surface_id)
        if operation == "createSurface":
            if "components" in body:
                graph_changes[surface_id] = f"{path}/createSurface"
                _upsert_components(state, body["components"], graph_changes[surface_id])
            if "dataModel" in body:
                model_changes[surface_id] = f"{path}/createSurface/dataModel"
                _create_data_model(state, body["dataModel"], model_changes[surface_id])
        elif operation == "updateComponents":
            graph_changes[surface_id] = f"{path}/updateComponents"
            _upsert_components(state, body.get("components"), graph_changes[surface_id])
        else:
            if "value" not in body:
                raise A2uiValidationError(
                    VALIDATION_FAILED,
                    "updateDataModel needs a value; set it to null to delete",
                    surface_id=surface_id,
                    path=f"{path}/updateDataModel",
                )
            model_changes[surface_id] = f"{path}/updateDataModel"
            _update_data_model(
                state, body.get("path", "/"), body["value"], model_changes[surface_id], padded
            )
    for surface_id in bytes_by_surface:
        state = result[surface_id]
        if surface_id in graph_changes:
            _check_graph(state, graph_changes[surface_id])
        if surface_id in model_changes:
            _check_data_model(state, model_changes[surface_id])
        _check_expanded_size(state)
    return result


def build_component_index(state: SurfaceState) -> ComponentIndex:
    """Index the actions ``state`` declares and how each is reached from root."""
    components = copy.deepcopy(state.components)
    direct, templated = _reachable_sets(components)
    actions: dict[str, ComponentAction] = {}
    for component_id, component in components.items():
        action = component.get("action")
        if not isinstance(action, dict) or not isinstance(action.get("event"), dict):
            continue
        event = action["event"]
        context_types: dict[str, str] = {}
        fixed_values: dict[str, object] = {}
        context = event.get("context") or {}
        for key, value in context.items():
            if _is_dynamic(value):
                context_types[key] = "any"
            else:
                fixed_values[key] = value
        actions[component_id] = ComponentAction(
            component_id=component_id,
            name=event["name"],
            context_types=context_types,
            fixed_values=fixed_values,
            templated=component_id in templated and component_id not in direct,
            conditional=False,
        )
    return ComponentIndex(
        components=components,
        root_resolved=ROOT_COMPONENT_ID in components,
        actions=actions,
    )


def message_target(message: Any) -> tuple[str, str]:
    """``(operation, surfaceId)`` of one message; raises ``A2uiValidationError`` if malformed."""
    return _message_target(message, "")


def mcp_surface_prefix(server_name: str) -> str:
    """
    The surface-id prefix for ``server_name``'s surfaces, e.g. ``"mcp:weather:"``.

    Characters an id segment can't hold become ``_``, plus a short hash of the
    name, so ``"a b"`` and ``"a/b"`` stay distinct and ``:`` never comes from it.
    A name that already ends like that hash gets one too, so no name is kept
    as another's normalized spelling.
    """
    segment = _NOT_SERVER_SEGMENT.sub("_", server_name)
    if segment != server_name or _HASH_SUFFIX.fullmatch(server_name):
        segment += "-" + hashlib.sha256(server_name.encode()).hexdigest()[:6]
    return f"{MCP_SURFACE_ID_PREFIX}{segment}:"


def surface_title(messages: list[dict[str, Any]], surface_id: str) -> str:
    """The title a creating batch gives ``surface_id`` on one line, else the id.

    The title is the ``metadata.extensions.omnigent_title`` extension.
    """
    for message in messages:
        create = message.get("createSurface")
        if isinstance(create, dict) and create.get("surfaceId") == surface_id:
            metadata = create.get("metadata")
            extensions = metadata.get("extensions") if isinstance(metadata, dict) else None
            title = extensions.get(TITLE_EXTENSION) if isinstance(extensions, dict) else None
            one_line = " ".join(title.split()) if isinstance(title, str) else ""
            if one_line:
                return one_line
    return surface_id


def surface_state_to_json(state: SurfaceState) -> str:
    return json.dumps(asdict(state), separators=(",", ":"))


def surface_state_from_json(text: str) -> SurfaceState:
    return SurfaceState(**json.loads(text))


def _json_depth(value: object) -> int:
    """Nesting depth of a JSON value, found without recursion; stops past the cap."""
    deepest = 0
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        if not isinstance(current, (dict, list)):
            continue
        deepest = max(deepest, depth)
        if deepest > MAX_JSON_DEPTH:
            return deepest
        children = current.values() if isinstance(current, dict) else current
        stack.extend((child, depth + 1) for child in children)
    return deepest


def _json_size(value: object) -> int:
    """Bytes of ``value`` as compact UTF-8 JSON, the measure every limit uses.

    :raises ValueError: For NaN or an infinity, which JSON can't carry.
    """
    text = json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return len(text.encode("utf-8"))


def _check_call_limits(messages: list[Any]) -> None:
    try:
        call_bytes = _json_size(messages)
    except (TypeError, ValueError) as exc:
        raise A2uiValidationError(VALIDATION_FAILED, f"messages must be JSON: {exc}") from exc
    if call_bytes > MAX_CALL_BYTES:
        raise A2uiValidationError(
            LIMIT_EXCEEDED, f"call is {call_bytes} bytes; the limit is {MAX_CALL_BYTES}"
        )
    component_count = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        for operation in ("createSurface", "updateComponents"):
            body = message.get(operation)
            if isinstance(body, dict) and isinstance(body.get("components"), list):
                component_count += len(body["components"])
    if component_count > MAX_CALL_COMPONENTS:
        raise A2uiValidationError(
            LIMIT_EXCEEDED,
            f"call has {component_count} components; the limit is {MAX_CALL_COMPONENTS}",
        )
    _check_function_calls(messages)


def _check_function_calls(messages: list[Any]) -> None:
    """Bound function calls before any is validated: how deep they nest, and how many.

    Depth counts calls nested through ``args``, as the web host counts it; web_core
    checks a depth only under a validation config, which the host doesn't pass.
    """
    calls = 0
    stack: list[tuple[Any, str, int]] = [(messages, "", 0)]  # value, pointer, calls above
    while stack:
        value, pointer, depth = stack.pop()
        if isinstance(value, list):
            stack.extend((item, f"{pointer}/{index}", depth) for index, item in enumerate(value))
            continue
        if not isinstance(value, dict):
            continue
        inner = depth
        if "@call" in value:
            calls += 1
            inner = depth + 1
            if inner > MAX_FUNCTION_CALL_DEPTH:
                raise A2uiValidationError(
                    VALIDATION_FAILED,
                    f"function calls nest deeper than {MAX_FUNCTION_CALL_DEPTH} levels",
                    path=pointer,
                )
            if calls > MAX_BATCH_FUNCTION_CALLS:
                raise A2uiValidationError(
                    VALIDATION_FAILED,
                    f"a call may hold at most {MAX_BATCH_FUNCTION_CALLS} function calls",
                    path=pointer,
                )
        for key, child in value.items():
            child_depth = inner if key == "args" else depth
            stack.append((child, f"{pointer}/{pointer_segment(str(key))}", child_depth))


def _message_target(message: Any, path: str) -> tuple[str, str]:
    """Return ``(operation, surface_id)`` for one message, or raise."""
    if not isinstance(message, dict):
        raise A2uiValidationError(VALIDATION_FAILED, "each message must be an object", path=path)
    if message.get("version") != PROTOCOL_VERSION:
        raise A2uiValidationError(
            VALIDATION_FAILED, f'version must be "{PROTOCOL_VERSION}"', path=path
        )
    if "deleteSurface" in message:
        raise A2uiValidationError(
            VALIDATION_FAILED,
            "deleteSurface is not accepted here; call sys_a2ui_delete",
            path=path,
        )
    for key in message:
        if key != "version" and key not in _OPERATIONS:
            raise A2uiValidationError(
                VALIDATION_FAILED,
                f"message key {key!r} is not allowed; a message has version and one of"
                f" {', '.join(_OPERATIONS)}",
                path=f"{path}/{pointer_segment(key)}",
            )
    operations = [key for key in message if key != "version"]
    if len(operations) != 1:
        raise A2uiValidationError(
            VALIDATION_FAILED,
            f"each message needs exactly one of {', '.join(_OPERATIONS)}",
            path=path,
        )
    operation = operations[0]
    body = message[operation]
    if not isinstance(body, dict):
        raise A2uiValidationError(VALIDATION_FAILED, f"{operation} must be an object", path=path)
    surface_id = body.get("surfaceId")
    for key in body:
        if key not in _OPERATION_KEYS[operation]:
            raise A2uiValidationError(
                VALIDATION_FAILED,
                f"{operation} key {key!r} is not allowed; it takes only"
                f" {', '.join(_OPERATION_KEYS[operation])}",
                surface_id=surface_id if isinstance(surface_id, str) else None,
                path=f"{path}/{operation}/{pointer_segment(key)}",
            )
    if not isinstance(surface_id, str) or not SURFACE_ID_PATTERN.fullmatch(surface_id):
        raise A2uiValidationError(
            VALIDATION_FAILED,
            f"surfaceId must be 1-{MAX_SURFACE_ID_LENGTH} characters from A-Z a-z 0-9 _ . : -",
            path=f"{path}/{operation}/surfaceId",
        )
    return operation, surface_id


def _check_create(body: dict[str, Any], surface_id: str, path: str) -> None:
    if body.get("catalogId") != CATALOG_ID:
        raise A2uiValidationError(
            VALIDATION_FAILED,
            f"catalogId must be {CATALOG_ID}",
            surface_id=surface_id,
            path=f"{path}/createSurface/catalogId",
        )
    if "sendDataModel" in body and not isinstance(body["sendDataModel"], bool):
        raise A2uiValidationError(
            VALIDATION_FAILED,
            "sendDataModel must be true or false",
            surface_id=surface_id,
            path=f"{path}/createSurface/sendDataModel",
        )
    if "metadata" in body:
        _check_metadata(body["metadata"], surface_id, f"{path}/createSurface/metadata")


def _check_metadata(metadata: Any, surface_id: str, path: str) -> None:
    """Accept only v1.0 metadata: ``extensions`` with identifier keys."""

    def fail(message: str, at: str = "") -> A2uiValidationError:
        return A2uiValidationError(
            VALIDATION_FAILED, message, surface_id=surface_id, path=f"{path}{at}"
        )

    if not isinstance(metadata, dict):
        raise fail("metadata must be an object")
    for key in metadata:
        if key != "extensions":
            hint = f"; put the title in extensions.{TITLE_EXTENSION}" if key == "title" else ""
            raise fail(f"metadata allows only extensions{hint}", f"/{pointer_segment(key)}")
    extensions = metadata.get("extensions", {})
    if not isinstance(extensions, dict):
        raise fail("metadata.extensions must be an object", "/extensions")
    for key in extensions:
        if not key.isidentifier():
            raise fail(
                f"extension key {key!r} must be an identifier",
                f"/extensions/{pointer_segment(key)}",
            )
    title = extensions.get(TITLE_EXTENSION)
    if title is not None and not (isinstance(title, str) and len(title) <= MAX_TITLE_LENGTH):
        raise fail(
            f"{TITLE_EXTENSION} must be a string of at most {MAX_TITLE_LENGTH} characters",
            f"/extensions/{TITLE_EXTENSION}",
        )


def _charge_instance(state: SurfaceState, surface_bytes: int, path: str) -> None:
    if (
        state.mutation_count + 1 > MAX_INSTANCE_MUTATIONS
        or state.total_bytes + surface_bytes > MAX_INSTANCE_BYTES
    ):
        raise A2uiValidationError(
            LIMIT_EXCEEDED, INSTANCE_LIMIT_MESSAGE, surface_id=state.surface_id, path=path
        )
    state.mutation_count += 1
    state.total_bytes += surface_bytes


def _upsert_components(state: SurfaceState, components: Any, path: str) -> None:
    if not isinstance(components, list):
        raise A2uiValidationError(
            VALIDATION_FAILED,
            "components must be an array",
            surface_id=state.surface_id,
            path=f"{path}/components",
        )
    if not components:
        raise A2uiValidationError(
            VALIDATION_FAILED,
            "components must not be empty",
            surface_id=state.surface_id,
            path=f"{path}/components",
        )
    seen: set[str] = set()
    for position, component in enumerate(components):
        component_path = f"{path}/components/{position}"
        _check_component(component, state.surface_id, component_path)
        if component["id"] in seen:
            raise A2uiValidationError(
                VALIDATION_FAILED,
                f"component id {component['id']!r} appears twice in this components array",
                surface_id=state.surface_id,
                path=f"{component_path}/id",
            )
        seen.add(component["id"])
        state.components[component["id"]] = component


def _check_component(component: Any, surface_id: str, path: str) -> None:
    def fail(message: str, at: str = "") -> A2uiValidationError:
        return A2uiValidationError(
            VALIDATION_FAILED, message, surface_id=surface_id, path=f"{path}{at}"
        )

    if not isinstance(component, dict):
        raise fail("each component must be an object")
    kind = component.get("component")
    if not isinstance(kind, str) or kind not in CATALOG_COMPONENTS:
        raise fail(f"component {kind!r} is not in catalog {CATALOG_ID}")
    if kind == "DateTimeInput":  # before the schema, whose format error would say less
        for key in ("value", "min", "max"):
            literal = component.get(key)
            if _has_offset(literal):
                raise fail(
                    f"DateTimeInput {key} is a local wall-clock time; drop its time-zone offset",
                    f"/{key}",
                )
            if isinstance(literal, str) and _LOWERCASE_SEPARATOR.match(literal):
                raise fail(
                    f"DateTimeInput {key} must separate the date and time with an uppercase T",
                    f"/{key}",
                )
    # The renderer's schema first, so the rules below can rely on the shape it enforces.
    error = component_error(component)
    if error is not None:
        raise fail(error[1], error[0])
    component_id = component["id"]
    if not component_id.isidentifier():
        raise fail(
            f"component id {component_id!r} must be an identifier: {_IDENTIFIER_RULE}", "/id"
        )
    if len(component_id) > MAX_NAME_LENGTH:
        raise fail(f"component id must be at most {MAX_NAME_LENGTH} characters")
    for key in ("children", "tabs"):
        if isinstance(component.get(key), list) and len(component[key]) > MAX_CHILDREN:
            raise A2uiValidationError(
                LIMIT_EXCEEDED,
                f"{key} may list at most {MAX_CHILDREN} components",
                surface_id=surface_id,
                path=f"{path}/{key}",
            )
    children = component.get("children")
    if _is_template(children) and len(children["path"]) > MAX_TEMPLATE_PATH_LENGTH:
        raise A2uiValidationError(
            LIMIT_EXCEEDED,
            f"a List template path may be at most {MAX_TEMPLATE_PATH_LENGTH} characters",
            surface_id=surface_id,
            path=f"{path}/children/path",
        )
    for reference, at in _child_references(component):
        if not reference.isidentifier():
            raise fail(f"child id {reference!r} must be an identifier: {_IDENTIFIER_RULE}", at)
    event = component.get("action", {}).get("event")
    if event is not None:
        if not event["name"]:  # the renderer would send it; agents get a nameless action
            raise fail("action.event needs a non-empty name", "/action/event/name")
        if len(event["name"]) > MAX_NAME_LENGTH:
            raise fail(
                f"action.event.name must be at most {MAX_NAME_LENGTH} characters",
                "/action/event/name",
            )
    if "@catalogId" in component and component["@catalogId"] != CATALOG_ID:
        raise fail(f"@catalogId must be {CATALOG_ID}, the surface's catalog", "/@catalogId")


_TEMPLATE_REFERENCE = "/children/componentId"
# DateTimeInput values are wall-clock times in the user's zone, never offset.
_TIME_OFFSET = re.compile(r"(?:[Zz]|[+-]\d{2}(?::?\d{2})?)$")
# The web host reads only an uppercase T between a date-time's date and time.
_LOWERCASE_SEPARATOR = re.compile(r"\d{4}-\d{2}-\d{2}t")


def _has_offset(value: Any) -> bool:
    """Whether a literal date-time or time string ends in a time-zone offset or ``Z``."""
    if not isinstance(value, str):
        return False
    _, separator, time = value.partition("T")
    if not separator and ":" not in value:
        return False  # a bare date has no time to offset
    return bool(_TIME_OFFSET.search(time if separator else value))


def _child_references(component: dict[str, Any]) -> list[tuple[str, str]]:
    """Each child id a validated component names, with its JSON Pointer suffix."""
    references: list[tuple[str, str]] = []
    if isinstance(component.get("child"), str):
        references.append((component["child"], "/child"))
    children = component.get("children")
    if _is_child_list(children):
        references.extend((child, f"/children/{index}") for index, child in enumerate(children))
    elif _is_template(children):
        references.append((children["componentId"], _TEMPLATE_REFERENCE))
    for index, tab in enumerate(component.get("tabs") or ()):
        references.append((tab["child"], f"/tabs/{index}/child"))
    return references


def _is_child_list(children: object) -> TypeGuard[list[str]]:
    return isinstance(children, list) and all(isinstance(child, str) for child in children)


def _is_template(children: object) -> TypeGuard[dict[str, Any]]:
    return (
        isinstance(children, dict)
        and isinstance(children.get("componentId"), str)
        and isinstance(children.get("path"), str)
    )


def _is_dynamic(value: Any) -> bool:
    return isinstance(value, dict) and ("@path" in value or "@call" in value)


def _child_edges(component: dict[str, Any]) -> list[tuple[str, bool]]:
    """``(child_id, through_template)`` for each child reference."""
    return [(child, at == _TEMPLATE_REFERENCE) for child, at in _child_references(component)]


def _check_graph(state: SurfaceState, path: str) -> None:
    """Reject a cycle or nesting deeper than MAX_NESTING_DEPTH below ``root``."""
    components = state.components
    if ROOT_COMPONENT_ID not in components:
        return
    heights: dict[str, int] = {}  # finished node -> nodes on its longest downward path
    on_path: set[str] = set()
    stack: list[tuple[str, list[str]]] = []

    def push(node: str) -> None:
        if len(stack) + 1 > MAX_NESTING_DEPTH:
            raise A2uiValidationError(
                VALIDATION_FAILED,
                f"components nest deeper than {MAX_NESTING_DEPTH} levels",
                surface_id=state.surface_id,
                path=path,
            )
        on_path.add(node)
        children = [child for child, _ in _child_edges(components[node]) if child in components]
        stack.append((node, children))

    push(ROOT_COMPONENT_ID)
    while stack:
        node, pending = stack[-1]
        if not pending:
            stack.pop()
            on_path.discard(node)
            child_heights = [
                heights[child] for child, _ in _child_edges(components[node]) if child in heights
            ]
            heights[node] = 1 + max(child_heights, default=0)
            continue
        child = pending.pop()
        if child in on_path:
            raise A2uiValidationError(
                VALIDATION_FAILED,
                f"component {child!r} is its own ancestor",
                surface_id=state.surface_id,
                path=path,
            )
        if child in heights:
            if len(stack) + heights[child] > MAX_NESTING_DEPTH:
                raise A2uiValidationError(
                    VALIDATION_FAILED,
                    f"components nest deeper than {MAX_NESTING_DEPTH} levels",
                    surface_id=state.surface_id,
                    path=path,
                )
            continue
        push(child)


def _reachable_sets(components: dict[str, dict[str, Any]]) -> tuple[set[str], set[str]]:
    """Components reachable from root directly, and through a List template."""
    direct: set[str] = set()
    templated: set[str] = set()
    if ROOT_COMPONENT_ID not in components:
        return direct, templated
    stack: list[tuple[str, bool]] = [(ROOT_COMPONENT_ID, False)]
    while stack:
        node, through_template = stack.pop()
        seen = templated if through_template else direct
        if node in seen or node not in components:
            continue
        seen.add(node)
        for child, via_template in _child_edges(components[node]):
            stack.append((child, through_template or via_template))
    return direct, templated


def _decode_pointer(pointer: Any, surface_id: str, path: str) -> list[str]:
    """The segments of a data-model pointer, decoded as the renderer decodes them."""

    def fail(message: str) -> A2uiValidationError:
        return A2uiValidationError(
            VALIDATION_FAILED, message, surface_id=surface_id, path=f"{path}/path"
        )

    if not isinstance(pointer, str) or (pointer and not pointer.startswith("/")):
        raise fail("path must be a JSON Pointer")
    segments = pointer.split("/")[1:]
    if len(segments) > MAX_POINTER_SEGMENTS:
        raise fail(f"path has more than {MAX_POINTER_SEGMENTS} segments")
    if not all(_POINTER_SEGMENT.fullmatch(segment) for segment in segments):
        raise fail("in a path, ~ must be followed by 0 or 1")
    # Empty segments are skipped, so "/" and "//" both address the root.
    tokens = [segment.replace("~1", "/").replace("~0", "~") for segment in segments if segment]
    for token in tokens:
        if token in _FORBIDDEN_SEGMENTS:
            raise fail(f"path segment {token!r} is not allowed")
    return tokens


def _create_data_model(state: SurfaceState, value: Any, path: str) -> None:
    """Apply ``createSurface.dataModel``, which the renderer sets key by key."""
    if not isinstance(value, dict):
        raise A2uiValidationError(
            VALIDATION_FAILED,
            "createSurface.dataModel must be an object",
            surface_id=state.surface_id,
            path=path,
        )
    for key in value:
        if key in _FORBIDDEN_SEGMENTS:
            raise A2uiValidationError(
                VALIDATION_FAILED,
                f"data model key {key!r} is not allowed",
                surface_id=state.surface_id,
                path=f"{path}/{pointer_segment(key)}",
            )
    # Setting a key to null removes it.
    state.data_model = copy.deepcopy(
        {key: entry for key, entry in value.items() if entry is not None}
    )


def _update_data_model(
    state: SurfaceState, pointer: Any, value: Any, path: str, padded: dict[str, int]
) -> None:
    tokens = _decode_pointer(pointer, state.surface_id, path)
    if not tokens:
        if value is None:
            state.data_model = {}
        elif isinstance(value, dict):
            state.data_model = copy.deepcopy(value)
        else:
            raise A2uiValidationError(
                VALIDATION_FAILED,
                "the root data model must be an object",
                surface_id=state.surface_id,
                path=path,
            )
    else:
        _set_pointer(
            state.data_model, tokens, copy.deepcopy(value), state.surface_id, path, padded
        )


def _check_data_model(state: SurfaceState, path: str) -> None:
    if _json_depth(state.data_model) > MAX_JSON_DEPTH:
        raise A2uiValidationError(
            VALIDATION_FAILED,
            f"the data model would nest deeper than {MAX_JSON_DEPTH} levels",
            surface_id=state.surface_id,
            path=path,
        )
    model_bytes = _json_size(state.data_model)
    if model_bytes > MAX_DATA_MODEL_BYTES:
        raise A2uiValidationError(
            LIMIT_EXCEEDED,
            f"data model is {model_bytes} bytes; the limit is {MAX_DATA_MODEL_BYTES}",
            surface_id=state.surface_id,
            path=path,
        )


def _set_pointer(
    model: dict[str, Any],
    tokens: list[str],
    value: Any,
    surface_id: str,
    path: str,
    padded: dict[str, int],
) -> None:
    """Write ``value`` at ``tokens`` as the renderer's ``DataModel.set`` does.

    Missing or null containers are created (an array when the next segment is
    an index), an index past an array's end leaves null holes, and ``None``
    removes: an object key is deleted, an array element becomes null in place.
    ``padded`` counts the holes per surface across the batch; once no data model
    could store them, the write is refused before the array grows.
    """

    def fail(message: str) -> A2uiValidationError:
        return A2uiValidationError(
            VALIDATION_FAILED, message, surface_id=surface_id, path=f"{path}/path"
        )

    if value is None:
        container = _resolve(model, tokens[:-1], fail)
        if isinstance(container, list):
            index = _array_index(tokens[-1], fail)
            if index < len(container):
                container[index] = None
        elif isinstance(container, dict):
            container.pop(tokens[-1], None)
        return  # removing what isn't there changes nothing
    container: Any = model
    for position, token in enumerate(tokens):
        key: Any = token
        if isinstance(container, list):
            key = _array_index(token, fail)
            if key > len(container):
                padded[surface_id] = padded.get(surface_id, 0) + key - len(container)
                if _NULL_BYTES * padded[surface_id] > MAX_DATA_MODEL_BYTES:
                    raise A2uiValidationError(
                        LIMIT_EXCEEDED,
                        f"this call would pad arrays with {padded[surface_id]} nulls, more"
                        f" than a {MAX_DATA_MODEL_BYTES}-byte data model holds; write arrays"
                        " from index 0",
                        surface_id=surface_id,
                        path=f"{path}/path",
                    )
            container.extend([None] * (key + 1 - len(container)))
        if position == len(tokens) - 1:
            container[key] = value
            return
        child = container[key] if isinstance(container, list) else container.get(key)
        if child is None:
            following = tokens[position + 1]
            child = [] if _ARRAY_INDEX.fullmatch(following) else {}
            container[key] = child
        elif not isinstance(child, (dict, list)):
            raise fail(f"path segment {token!r} holds a value, not an object or array")
        container = child


def _array_index(token: str, fail: Callable[[str], A2uiValidationError]) -> int:
    """``token`` as an array index; ``-`` and other non-numbers are refused."""
    if not _ARRAY_INDEX.fullmatch(token):
        raise fail(f"array index {token!r} must be a number; appending with - is not supported")
    if int(token) > MAX_ARRAY_INDEX:
        raise fail(f"array index {token} is past {MAX_ARRAY_INDEX}")
    return int(token)


def _resolve(
    model: Any, tokens: list[str], fail: Callable[[str], A2uiValidationError] | None = None
) -> Any:
    """The value at ``tokens``, or ``_MISSING``, read as the renderer reads it.

    With ``fail``, a non-index segment on an array is an error, not a miss.
    """
    current = model
    for token in tokens:
        if isinstance(current, dict):
            if token not in current:
                return _MISSING
            current = current[token]
        elif isinstance(current, list):
            if not _ARRAY_INDEX.fullmatch(token):
                if fail is not None:
                    _array_index(token, fail)
                return _MISSING
            if int(token) >= len(current):
                return _MISSING
            current = current[int(token)]
        else:
            return _MISSING
    return current


def _check_expanded_size(state: SurfaceState) -> None:
    """Reject a surface that draws more than MAX_EXPANDED_COMPONENTS instances.

    Counts what the renderer draws from root: a List template's child once per
    row of its list in the current data model, and a shared child once per
    reference. Every queued instance will be counted, so the walk stops as
    soon as the queue alone passes the budget. Each component's children are
    read once, so an instance costs only the children it queues.
    """
    components = state.components
    if ROOT_COMPONENT_ID not in components:
        return
    edges: dict[str, list[tuple[str, _Template | None]]] = {}
    drawn = 0
    stack: list[tuple[str, list[str]]] = [(ROOT_COMPONENT_ID, [])]
    while stack:
        node, context = stack.pop()
        drawn += 1
        if node not in edges:
            edges[node] = _drawn_children(components, components[node])
        for child, template in edges[node]:
            if template is None:
                stack.append((child, context))
            else:
                rows = _template_rows(state.data_model, template, context)
                if len(rows) > MAX_LIST_EXPANSION:
                    raise A2uiValidationError(
                        LIMIT_EXCEEDED,
                        f"a List template expands to {len(rows)} rows; the limit is"
                        f" {MAX_LIST_EXPANSION}",
                        surface_id=state.surface_id,
                    )
                stack.extend((child, row) for row in rows)
            if drawn + len(stack) > MAX_EXPANDED_COMPONENTS:
                raise A2uiValidationError(
                    LIMIT_EXCEEDED,
                    f"the surface would draw more than {MAX_EXPANDED_COMPONENTS} components,"
                    " counting each List row; draw fewer",
                    surface_id=state.surface_id,
                )


@dataclass(frozen=True)
class _Template:
    """A List template's decoded path; a relative one resolves in each row's context."""

    relative: bool
    tokens: list[str]


def _drawn_children(
    components: dict[str, dict[str, Any]], component: dict[str, Any]
) -> list[tuple[str, _Template | None]]:
    """The children of ``component`` that exist, each with its template if it has one."""
    drawn: list[tuple[str, _Template | None]] = []
    for child, at in _child_references(component):
        if child not in components:
            continue
        template = None
        if at == _TEMPLATE_REFERENCE:
            template = _decode_template(component["children"]["path"])
            if template is None:
                continue  # the renderer draws no rows for a path it can't read
        drawn.append((child, template))
    return drawn


def _decode_template(template_path: str) -> _Template | None:
    relative = not template_path.startswith("/")
    try:
        tokens = _decode_pointer("/" + template_path if relative else template_path, "", "")
    except A2uiValidationError:
        return None
    return _Template(relative, tokens)


def _template_rows(model: Any, template: _Template, context: list[str]) -> list[list[str]]:
    """The data paths of a List template's rows in ``context``."""
    base = [*context, *template.tokens] if template.relative else template.tokens
    rows = _resolve(model, base)
    if isinstance(rows, list):
        return [[*base, str(index)] for index in range(len(rows))]
    if isinstance(rows, dict):
        return [[*base, key] for key in rows]
    return []
