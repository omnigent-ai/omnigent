"""Builds the space preview's SDK copies from the web app's sources, in pure Python.

The preview needs three files that the app's TypeScript defines: the ``window.omnigent`` runtime,
the design-kit stylesheet, and the frame's contract (Content Security Policy, sandbox, and the
bootstrap config with the protocol limits and method capabilities). They are not committed.
``setup.py`` writes them into the wheel at build time. ``preview.py`` renders them in memory from a
checkout and writes nothing into the tree.

This module has no third-party dependencies and is loaded by file path from ``setup.py`` as well
as imported by ``preview.py``, so it must stay importable from either place.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

GENERATED_FILE_NAMES = ("sdk_runtime.js", "design_kit.css", "frame_contract.json")

_RUNTIME_SOURCE = "omnigentSdkRuntimeSource.ts"
_DESIGN_KIT_SOURCE = "spaceDesignKit.ts"
_PROTOCOL_SOURCE = "spaceProtocol.ts"
_FRAME_SOURCE = "../host/SpaceFrame.tsx"


def _template_literal(text: str, name: str, source: str) -> str:
    """The value of ``export const <name> = `...` ``, with TypeScript escapes applied.

    Only the escapes for a backtick, a dollar sign and a backslash are accepted. Anything else
    would change the emitted text in a way this reader does not model, so it fails instead.
    """
    start_marker = f"export const {name} = `"
    if start_marker not in text:
        raise ValueError(f"{source}: no `{name}` template literal")
    index = text.index(start_marker) + len(start_marker)
    out: list[str] = []
    while True:
        char = text[index]
        if char == "`":
            return "".join(out)
        if char == "\\":
            escaped = text[index + 1]
            if escaped not in "`$\\":
                raise ValueError(f"{source}: unsupported escape \\{escaped} in {name}")
            out.append(escaped)
            index += 2
            continue
        if char == "$" and text[index + 1] == "{":
            raise ValueError(f"{source}: interpolation in {name} is not plain text")
        out.append(char)
        index += 1


def _quoted_strings(block: str) -> list[str]:
    return re.findall(r'"((?:[^"\\]|\\.)*)"', block)


def _const_block(text: str, pattern: str, source: str) -> str:
    match = re.search(pattern, text, re.S)
    if match is None:
        raise ValueError(f"{source}: expected block matching {pattern!r}")
    return match.group(1)


def _number(expression: str) -> int:
    cleaned = expression.replace("_", "").strip()
    if not re.fullmatch(r"[\d\s*+()-]+", cleaned):
        raise ValueError(f"not a plain number expression: {expression!r}")
    return int(eval(cleaned, {"__builtins__": {}}, {}))


def _host_policy(spaces_web: Path) -> str:
    """The parent document's policy: ``buildSpaceHostDocument`` embeds the space frame with it.

    ``frame-src 'none'`` there is what stops the space from navigating its own frame elsewhere.
    """
    source = _FRAME_SOURCE
    text = (spaces_web / "host" / "SpaceFrame.tsx").read_text()
    block = _const_block(
        text,
        r"export function buildSpaceHostDocument\(.*?\): string \{(.*?)\n\}",
        source,
    )
    policy = re.search(r'content="(frame-src [^"]+)"', block)
    if policy is None:
        raise ValueError(f"{source}: buildSpaceHostDocument has no frame-src policy")
    return policy.group(1)


def _csp_and_sandbox(spaces_web: Path) -> tuple[str, str]:
    source = _FRAME_SOURCE
    text = (spaces_web / "host" / "SpaceFrame.tsx").read_text()
    block = _const_block(
        text,
        r"export const SPACE_CONTENT_SECURITY_POLICY = \[(.*?)\]\.join\(\"; \"\);",
        source,
    )
    policy = "; ".join(_quoted_strings(block))
    sandbox = re.search(r'export const SPACE_FRAME_SANDBOX = "([^"]+)";', text)
    if sandbox is None:
        raise ValueError(f"{source}: no SPACE_FRAME_SANDBOX")
    return policy, sandbox.group(1)


def _protocol(spaces_web: Path) -> dict:
    source = f"sdk/{_PROTOCOL_SOURCE}"
    text = (spaces_web / "sdk" / _PROTOCOL_SOURCE).read_text()
    version = re.search(r"export const SPACE_PROTOCOL_VERSION = (\d+);", text)
    if version is None:
        raise ValueError(f"{source}: no SPACE_PROTOCOL_VERSION")
    message_types = dict(re.findall(r'export const (SPACE_\w+_MESSAGE_TYPE) = "([^"]+)";', text))
    limits_block = _const_block(text, r"export const SPACE_LIMITS = \{(.*?)\} as const;", source)
    limits = {
        key: _number(expression)
        for key, expression in re.findall(r"^\s*(\w+):\s*([^,\n]+),", limits_block, re.M)
    }
    capability_block = _const_block(
        text, r"export const SPACE_METHOD_CAPABILITY[^=]*= \{(.*?)\};", source
    )
    capability = {
        method: (cap or None)
        for method, cap, _null in re.findall(
            r'"([\w.]+)":\s*(?:"([\w.]+)"|(null))', capability_block
        )
    }
    mutating = _quoted_strings(
        _const_block(
            text,
            r"export const SPACE_MUTATING_METHODS[^=]*= new Set<[^>]*>\(\[(.*?)\]\)",
            source,
        )
    )
    pattern = re.search(r"export const SPACE_PROJECT_ID_PATTERN = /(.+)/;", text)
    if pattern is None:
        raise ValueError(f"{source}: no SPACE_PROJECT_ID_PATTERN")
    return {
        "version": int(version[1]),
        "messageTypes": dict(message_types),
        "limits": limits,
        "methodCapability": capability,
        "mutatingMethods": mutating,
        "projectIdPattern": pattern[1],
    }


def _theme_token_names(spaces_web: Path) -> list[str]:
    source = f"sdk/{_DESIGN_KIT_SOURCE}"
    text = (spaces_web / "sdk" / _DESIGN_KIT_SOURCE).read_text()
    sources = _const_block(
        text, r"export const SPACE_THEME_TOKEN_SOURCES = \{(.*?)\} as const;", source
    )
    derived = _const_block(
        text, r"export const SPACE_THEME_DERIVED_TOKEN_NAMES = \[(.*?)\] as const;", source
    )
    return re.findall(r'"(--omni-[\w-]+)":', sources) + _quoted_strings(derived)


def _frame_contract(spaces_web: Path) -> dict:
    policy, sandbox = _csp_and_sandbox(spaces_web)
    protocol = _protocol(spaces_web)
    message_types = protocol["messageTypes"]
    config = {
        "protocol": protocol["version"],
        "helloType": message_types["SPACE_HELLO_MESSAGE_TYPE"],
        "leavingType": message_types["SPACE_LEAVING_MESSAGE_TYPE"],
        "reportType": message_types["SPACE_REPORT_MESSAGE_TYPE"],
        "connectType": message_types["SPACE_CONNECT_MESSAGE_TYPE"],
        "limits": protocol["limits"],
        "methodCapability": protocol["methodCapability"],
        "mutatingMethods": protocol["mutatingMethods"],
        "projectIdPattern": protocol["projectIdPattern"],
        "themeTokens": _theme_token_names(spaces_web),
    }
    return {
        "hostContentSecurityPolicy": _host_policy(spaces_web),
        "_generated_from": [
            "web/src/spaces/host/SpaceFrame.tsx",
            "web/src/spaces/sdk/spaceProtocol.ts",
            "web/src/spaces/sdk/spaceDesignKit.ts",
        ],
        "contentSecurityPolicy": policy,
        "sandbox": sandbox,
        "bootstrapConfig": config,
    }


def render_assets(spaces_web: Path) -> dict[str, str]:
    """The generated files' contents, read from the app's ``web/src/spaces`` directory.

    Keys are the names in ``GENERATED_FILE_NAMES``. Raises ``ValueError`` when the sources no
    longer have the structure this reader expects, which is the failure a test should catch.
    """
    runtime = _template_literal(
        (spaces_web / "sdk" / _RUNTIME_SOURCE).read_text(),
        "OMNIGENT_SDK_RUNTIME_SOURCE",
        f"sdk/{_RUNTIME_SOURCE}",
    )
    kit = _template_literal(
        (spaces_web / "sdk" / _DESIGN_KIT_SOURCE).read_text(),
        "SPACE_DESIGN_KIT_CSS",
        f"sdk/{_DESIGN_KIT_SOURCE}",
    )
    note = "Generated at build time from web/src/spaces; do not edit."
    return {
        "sdk_runtime.js": f"// {note}\n{runtime}\n",
        "design_kit.css": f"/* {note} */\n{kit}",
        "frame_contract.json": json.dumps(_frame_contract(spaces_web), indent=2) + "\n",
    }


def write_assets(spaces_web: Path, target_dir: Path) -> list[Path]:
    """Writes the generated files into ``target_dir`` and returns their paths."""
    target_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, content in render_assets(spaces_web).items():
        path = target_dir / name
        path.write_text(content)
        written.append(path)
    return written
