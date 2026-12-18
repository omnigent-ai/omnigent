"""Component props checked as strictly as the web renderer checks them.

``schemas/`` holds web_core 0.16.1's ``catalogs/basic/catalog.json`` and the
``common_types.json`` it refers to, byte for byte. The renderer validates each
component's props with a strict zod schema generated from those definitions,
plus the common envelope keys (``@catalogId``, ``@accessibility``,
``@metadata``, and ``@checks`` on checkable components). It draws an error in
place of a surface with a component it rejects, so this module refuses the
same components first. Icon is the web's own: host glyph names, no other props.
The host's catalog has every basic function but openUrl.
"""

from __future__ import annotations

import datetime
import functools
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from jsonschema import FormatChecker
from jsonschema.exceptions import best_match
from jsonschema.validators import validator_for
from referencing import Registry, Resource

# The one catalog Omnigent surfaces use: the basic catalog, Icon swapped for the host's.
CATALOG_ID = "urn:omnigent:a2ui:catalog:basic-subset:v1"
SCHEMAS_DIR = Path(__file__).parent / "schemas"
_CATALOG_FILE = "basic_catalog_v1.json"
_COMMON_TYPES_FILE = "common_types_v1.json"
ICON_NAMES = frozenset({  # host-owned glyph allowlist, the web Icon's enum
    "check", "close", "info", "warning", "error", "calendar", "clock", "search",
    "file", "folder", "user", "settings", "add", "remove", "edit", "send",
})  # fmt: skip
# Longest schema message passed on; a failed oneOf can quote a large value.
_MAX_MESSAGE_CHARS = 300
_IDENTIFIER_FORMAT = "omnigent-identifier"
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# Local wall-clock times only; DateTimeInput values carry no time-zone offset.
_TIME = re.compile(r"\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?")
# Single-@ keys the renderer reads as directives below a component's root; it
# refuses any other, except under @metadata, which it doesn't walk.
_DIRECTIVES = frozenset({"@path", "@call"})


def _is_date(value: object) -> bool:
    if not isinstance(value, str):
        return True
    if not _DATE.fullmatch(value):
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_time(value: object) -> bool:
    if not isinstance(value, str):
        return True
    if not _TIME.fullmatch(value):
        return False
    try:
        datetime.time.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_date_time(value: object) -> bool:
    if not isinstance(value, str):
        return True
    date, separator, time = value.partition("T")  # only uppercase, as the web host reads it
    return bool(separator) and _is_date(date) and _is_time(time)


def _is_identifier(value: object) -> bool:
    return not isinstance(value, str) or value.isidentifier()


def _format_checker() -> FormatChecker:
    """Exclusive ISO date, time and date-time formats, for DateTimeInput's min and max."""
    checker = FormatChecker(formats=())
    checker.checks("date")(_is_date)
    checker.checks("time")(_is_time)
    checker.checks("date-time")(_is_date_time)
    checker.checks(_IDENTIFIER_FORMAT)(_is_identifier)
    return checker


def _declared_keys(schema: dict[str, Any], resolver: Any) -> set[str]:
    """The property names ``schema`` declares, through ``allOf`` and ``$ref``."""
    keys = set(schema.get("properties", {}))
    for part in schema.get("allOf", ()):
        keys |= _declared_keys(part, resolver)
    if "$ref" in schema:
        resolved = resolver.lookup(schema["$ref"])
        keys |= _declared_keys(resolved.contents, resolved.resolver)
    return keys


@dataclass(frozen=True)
class _Validators:
    """Validators built once: per component kind, and per catalog function."""

    components: dict[str, tuple[frozenset[str], Any]]  # kind -> allowed keys, validator
    functions: dict[str, Any]  # function name -> validator of one call to it


@functools.cache
def _validators() -> _Validators:
    catalog = json.loads((SCHEMAS_DIR / _CATALOG_FILE).read_text())
    common = json.loads((SCHEMAS_DIR / _COMMON_TYPES_FILE).read_text())
    # Python's re has no \p{XID_*}; the same rule, identifier keys, as a format.
    common["$defs"]["Extensions"] = {
        "type": "object",
        "propertyNames": {"format": _IDENTIFIER_FORMAT},
    }
    # Every Dynamic* value is a oneOf whose FunctionCall branch is a oneOf over every
    # catalog function, each descending into its args, so nested calls cost
    # exponentially. A value only needs the call's shape here; each call is then
    # checked once against its own function (see _call_error).
    common["$defs"]["FunctionCall"] = {
        "type": "object",
        "properties": {"@call": {"type": "string"}},
        "required": ["@call"],
    }
    catalog_resource = Resource.from_contents(catalog)
    common_resource = Resource.from_contents(common)
    # Each file names the other by bare file name, which resolves beside its own
    # $id rather than to the other's; register both under those URIs as well.
    registry = Registry().with_resources(
        [
            (catalog["$id"], catalog_resource),
            (urljoin(common["$id"], "catalog.json"), catalog_resource),
            (common["$id"], common_resource),
            (urljoin(catalog["$id"], "common_types.json"), common_resource),
        ]
    )
    resolver = registry.resolver(base_uri=catalog["$id"])
    envelope = {"$ref": f"{common['$id']}#/$defs/ComponentCommon"}
    definitions: dict[str, dict[str, Any]] = {
        name: {"$ref": f"{catalog['$id']}#/components/{name}"} for name in catalog["components"]
    }
    definitions["Icon"] = {
        "type": "object",
        "properties": {
            "component": {"const": "Icon"},
            "name": {"enum": sorted(ICON_NAMES)},
            "weight": {"$ref": f"{catalog['$id']}#/$defs/Weight"},
        },
        "required": ["component", "name"],
    }
    validator = validator_for(catalog)
    checker = _format_checker()

    def build(schema: dict[str, Any]) -> Any:
        return validator(schema, registry=registry, format_checker=checker)

    envelope_keys = _declared_keys(envelope, resolver)
    call_common = {"$ref": f"{common['$id']}#/$defs/FunctionCommon"}
    calls = {
        name: {"$ref": f"{catalog['$id']}#/functions/{name}"}
        for name in catalog["functions"]
        if name != "openUrl"  # it leaves the chat, so the host's catalog drops it
    }
    calls["@index"] = {"$ref": f"{common['$id']}#/$defs/IndexSystemFunction"}
    return _Validators(
        components={
            name: (
                frozenset(_declared_keys(definition, resolver) | envelope_keys),
                build({"allOf": [definition, envelope]}),
            )
            for name, definition in definitions.items()
        },
        functions={
            name: build({"allOf": [call_common, call], "unevaluatedProperties": False})
            for name, call in calls.items()
        },
    )


def component_error(component: dict[str, Any]) -> tuple[str, str] | None:
    """The first way ``component`` breaks the renderer's rules for its kind, or ``None``.

    :returns: ``(pointer, message)``, with the pointer relative to the
        component, e.g. ``("/variant", "Text.variant: 'h4' is not one of ...")``.
    """
    kind = component.get("component")
    validators = _validators()
    if not isinstance(kind, str) or kind not in validators.components:
        return None
    allowed, validator = validators.components[kind]
    for key in component:
        if key not in allowed:
            return "/" + pointer_segment(key), f"{kind} key {key!r} is not allowed"
    # One walk: directives before the schema, whose message for them says less;
    # function calls after it, each against its own function.
    calls: list[tuple[dict[str, Any], str]] = []
    stack: list[tuple[Any, str]] = [(component, "")]
    while stack:
        value, pointer = stack.pop()
        if isinstance(value, dict):
            if pointer:  # the root's keys are the allowlisted ones
                error = _directive_error(value, pointer)
                if error is not None:
                    return error
            if "@call" in value:
                calls.append((value, pointer))
            stack.extend(
                (child, f"{pointer}/{pointer_segment(str(key))}")
                for key, child in value.items()
                if pointer or key != "@metadata"
            )
        elif isinstance(value, list):
            stack.extend((child, f"{pointer}/{index}") for index, child in enumerate(value))
    error = _first_error(validator, component, kind)
    if error is not None:
        return error
    for call, pointer in calls:
        error = _call_error(validators.functions, call, pointer)
        if error is not None:
            return error
    return None


def _directive_error(value: dict[str, Any], pointer: str) -> tuple[str, str] | None:
    for key in value:
        if not isinstance(key, str) or key in _DIRECTIVES:
            continue
        if key.startswith("@") and not key.startswith("@@"):
            return (
                f"{pointer}/{pointer_segment(key)}",
                f"{key!r} is not a directive: only @path and @call may start with one @;"
                f" write a literal key as '@{key}'",
            )
    return None


def _call_error(
    functions: dict[str, Any], call: dict[str, Any], pointer: str
) -> tuple[str, str] | None:
    """How one call breaks its function's definition; calls in its args are checked apart."""
    name = call["@call"]
    validator = functions.get(name) if isinstance(name, str) else None
    if validator is None:
        return f"{pointer}/@call", f"function {name!r} is not in the catalog"
    # The renderer resolves a call's catalogId and finds no catalog but the surface's.
    if "catalogId" in call and call["catalogId"] != CATALOG_ID:
        return f"{pointer}/catalogId", f"function {name!r} must use the catalog {CATALOG_ID}"
    error = _first_error(validator, call, name)
    return None if error is None else (pointer + error[0], error[1])


def _first_error(validator: Any, value: Any, subject: str) -> tuple[str, str] | None:
    error = best_match(validator.iter_errors(value))
    if error is None:
        return None
    segments = [str(segment) for segment in error.absolute_path]
    pointer = "".join("/" + pointer_segment(segment) for segment in segments)
    where = ".".join([subject, *segments])
    return pointer, f"{where}: {error.message}"[:_MAX_MESSAGE_CHARS]


def pointer_segment(token: str) -> str:
    """``token`` as one JSON Pointer segment."""
    return token.replace("~", "~0").replace("/", "~1")
