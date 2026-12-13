"""Flag client code that calls the Omnigent server without the shared transient-error retry.

The runner, host, CLI, native harness forwarders and hooks reach the server's ``/v1`` API
over httpx (and WebSockets for tunnels). A request sent once fails on the first 429 or 503
from the server or the platform in front of it. Every such call should go through one of
the canonical retry modules:

* ``omnigent/util/http_retry.py``: ``wait_out_rate_limits``, ``retry_unaccepted``,
  ``RateLimitGate``, ``retry_wait_seconds`` and the rest of that module;
* ``omnigent/sdk_rate_limit.py``: ``RateLimitRetryTransport`` for SDK and CLI clients;
* ``omnigent/server_rejection.py``: the CLI's ``send_waiting_out_rate_limits`` and
  ``RateLimitRetryingClient``, and ``server_rejection`` to tell a ban from a limit.

A *server call* is an httpx-style verb call (``get``, ``post``, ``request``, ...) or a
WebSocket ``connect`` whose URL is a string or f-string naming a ``/v1/`` route. It is
retried when the function making it uses a name from one of those modules, when that
function is passed to one (``wait_out_rate_limits(send)``), or when the call sits inside
the arguments of one. The rule matches modules, not function names, so a new entry point
added to them counts at once.

Not scanned: server-side packages, which call runners rather than the server; route
decorators; and the Python SDK's calls on its own client, which sends through the
transport its caller supplies (the CLI installs ``RateLimitRetryTransport``). In the SDK,
only module-level ``httpx`` calls, which bypass that transport, are flagged.

Calls that predate the rule are grandfathered per file in
``server_call_retry_baseline.json``. A file may not exceed its count, and a file below its
count must lower it, so migrations ratchet the baseline down. A call that must fail fast,
such as a liveness probe, carries
``# custom-lint: disable=server-call-retry -- <reason>`` on its first line; the reason is
required.
"""

from __future__ import annotations

import ast
import io
import json
import re
import subprocess
import sys
import tokenize
from collections.abc import Iterator
from pathlib import Path

from dev.lint._framework import disabled_rules_by_line

RULE_NAME = "server-call-retry"
HINT = (
    "Send server calls through the shared transient-error retry, e.g.\n"
    "`resp = await wait_out_rate_limits(lambda: client.post(path, json=body))` from\n"
    "omnigent/util/http_retry.py, a client on omnigent.sdk_rate_limit.RateLimitRetryTransport,\n"
    "or, in sync CLI code, omnigent.server_rejection.send_waiting_out_rate_limits.\n"
    "A call that must fail fast can opt out with\n"
    "`# custom-lint: disable=server-call-retry -- <reason>` on its first line.\n"
    "After migrating grandfathered calls, lower that file's count in\n"
    "dev/lint/server_call_retry_baseline.json."
)
BASELINE = Path(__file__).with_name("server_call_retry_baseline.json")
CANONICAL_MODULES = frozenset(
    {"omnigent.util.http_retry", "omnigent.sdk_rate_limit", "omnigent.server_rejection"}
)
SCANNED_ROOTS = ("omnigent/", "sdks/python-client/omnigent_client/")
# Server-side code calls runners and other servers, not the server's client API.
SERVER_SIDE = ("omnigent/server/", "omnigent/planes/", "omnigent/factory/", "omnigent/stores/")
SDK_ROOT = "sdks/python-client/omnigent_client/"
HTTP_VERBS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})
# These take the method first and the URL second.
METHOD_FIRST = frozenset({"request", "stream"})
WEBSOCKET_CONNECTS = frozenset({"connect", "ws_connect"})
URL_KEYWORDS = frozenset({"url", "uri"})
# A /v1 path at the start of the URL or right after an interpolated base URL.
_SERVER_ROUTE = re.compile(r"(?:^|\{\})/v1(?:/|$)")
_REASON = re.compile(r"custom-lint:\s*disable(?:-next)?=[a-z0-9,\s-]*\bserver-call-retry\b(.*)")


def _module_name(path: str) -> str:
    """``omnigent/runner/app.py`` -> ``omnigent.runner.app``; SDK paths keep their package."""
    name = path.removeprefix("sdks/python-client/").removesuffix(".py")
    return name.removesuffix("/__init__").replace("/", ".")


def _imported_module(node: ast.ImportFrom, module: str, path: str) -> str:
    if node.level == 0:
        return node.module or ""
    package = module.split(".")
    if not path.endswith("/__init__.py"):
        package = package[:-1]
    base = package[: len(package) - (node.level - 1)]
    return ".".join([*base, node.module] if node.module else base)


def _canonical_names(tree: ast.AST, module: str, path: str) -> tuple[set[str], set[str]]:
    """Return names bound to canonical members, and aliases bound to canonical modules."""
    names: set[str] = set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = _imported_module(node, module, path)
            for alias in node.names:
                bound = alias.asname or alias.name
                if source in CANONICAL_MODULES:
                    names.add(bound)
                elif f"{source}.{alias.name}" in CANONICAL_MODULES:
                    modules.add(bound)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in CANONICAL_MODULES:
                    # ``import a.b.c`` binds ``a``; ``import a.b.c as m`` binds ``m``.
                    modules.add(alias.asname or alias.name.split(".")[0])
    return names, modules


def _httpx_aliases(tree: ast.AST) -> set[str]:
    return {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "httpx"
    }


def _uses(node: ast.AST, names: set[str], modules: set[str]) -> bool:
    """Whether *node* references a canonical member, directly or through its module."""
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id in names:
            return True
        if isinstance(child, ast.Attribute):
            root = child
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name) and root.id in modules:
                return True
    return False


def _url_text(node: ast.AST) -> str | None:
    """The literal text of a URL argument, with each interpolation as ``{}``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value if isinstance(part, ast.Constant) else "{}" for part in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _url_text(node.left), _url_text(node.right)
        if left is None and right is None:
            return None
        return (left if left is not None else "{}") + (right if right is not None else "{}")
    return None


def _url_arguments(call: ast.Call, verb: str) -> list[ast.expr]:
    position = 1 if verb in METHOD_FIRST else 0
    positional = call.args[position : position + 1]
    return [*positional, *(kw.value for kw in call.keywords if kw.arg in URL_KEYWORDS)]


def _call_verb(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def _is_server_call(call: ast.Call) -> bool:
    verb = _call_verb(call)
    if verb not in HTTP_VERBS | METHOD_FIRST | WEBSOCKET_CONNECTS:
        return False
    texts = (_url_text(argument) for argument in _url_arguments(call, verb))
    return any(text is not None and _SERVER_ROUTE.search(text) for text in texts)


def _passed_to_canonical(tree: ast.AST, names: set[str], modules: set[str]) -> set[str]:
    """Names of functions handed to a canonical helper, e.g. ``wait_out_rate_limits(send)``."""
    passed: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _uses(node.func, names, modules)):
            continue
        for argument in [*node.args, *(kw.value for kw in node.keywords)]:
            if isinstance(argument, ast.Lambda) and isinstance(argument.body, ast.Call):
                argument = argument.body.func  # lambda: send(client)
            elif isinstance(argument, ast.Call) and argument.args:  # partial(send, client)
                argument = argument.args[0]
            if isinstance(argument, ast.Name):
                passed.add(argument.id)
            elif isinstance(argument, ast.Attribute) and argument.attr not in HTTP_VERBS:
                passed.add(argument.attr)
    return passed


def _walk(
    node: ast.AST, functions: tuple[ast.AST, ...], in_canonical_call: bool, context: _Context
) -> Iterator[tuple[ast.Call, ast.AST | None, bool]]:
    """Yield each call with its innermost enclosing function and whether a helper wraps it."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for decorator in child.decorator_list:
                context.decorators.update(id(sub) for sub in ast.walk(decorator))
        inner = functions
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inner = (*functions, child)
        wrapped = in_canonical_call
        if isinstance(child, ast.Call):
            if id(child) not in context.decorators:
                yield child, inner[-1] if inner else None, in_canonical_call
            wrapped = in_canonical_call or _uses(child.func, context.names, context.modules)
        yield from _walk(child, inner, wrapped, context)


class _Context:
    def __init__(self, names: set[str], modules: set[str]) -> None:
        self.names = names
        self.modules = modules
        self.decorators: set[int] = set()


def _opt_outs_without_reason(source: str) -> list[int]:
    lines = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type != tokenize.COMMENT:
                continue
            match = _REASON.search(token.string)
            if match is not None and not re.match(r"\s*--\s*\S", match.group(1)):
                lines.append(token.start[0])
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return lines


def unretried_server_calls(source: str, path: str) -> list[int]:
    """Return the first line of each server call in *source* that no retry helper covers.

    :param source: Python source of the file.
    :param path: Repo-relative path, e.g. ``"omnigent/runner/app.py"``; it decides how
        relative imports resolve and whether SDK rules apply.
    :returns: Sorted line numbers, plus the line of any opt-out that lacks a reason.
    """
    tree = ast.parse(source)
    names, modules = _canonical_names(tree, _module_name(path), path)
    context = _Context(names, modules)
    passed = _passed_to_canonical(tree, names, modules)
    httpx_aliases = _httpx_aliases(tree)
    disabled = disabled_rules_by_line(source)
    lines = set()
    for call, function, wrapped in _walk(tree, (), False, context):
        if wrapped or not _is_server_call(call):
            continue
        if path.startswith(SDK_ROOT) and not (
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id in httpx_aliases
        ):
            continue  # The SDK's own client sends through its caller's transport.
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            function.name in passed or _uses(function, names, modules)
        ):
            continue
        if RULE_NAME in disabled.get(call.lineno, ()):
            continue
        lines.add(call.lineno)
    lines.update(_opt_outs_without_reason(source))
    return sorted(lines)


def compare_with_baseline(found: dict[str, list[int]], baseline: dict[str, int]) -> list[str]:
    """Report files above their grandfathered count, and files whose count can be lowered."""
    violations = []
    for name, lines in sorted(found.items()):
        allowed = baseline.get(name, 0)
        if len(lines) > allowed:
            where = ", ".join(str(line) for line in lines)
            violations.append(
                f"{name}:{lines[0]}: {len(lines)} server call(s) without the shared retry "
                f"(lines {where}); {allowed} grandfathered"
            )
    for name, allowed in sorted(baseline.items()):
        remaining = len(found.get(name, []))
        if remaining < allowed:
            violations.append(
                f"{name}: {remaining} unretried server call(s) left but {allowed} grandfathered; "
                f"lower its count in {BASELINE.name}"
            )
    return violations


def _scanned(name: str) -> bool:
    return (
        name.endswith(".py")
        and "/tests/" not in f"/{name}"
        and not name.startswith(SERVER_SIDE)
        and _module_name(name) not in CANONICAL_MODULES
    )


def _file_lines(name: str) -> tuple[str, list[int]]:
    try:
        source = Path(name).read_text()
        # Most modules never name a /v1 route; skip parsing them.
        if "/v1" not in source and RULE_NAME not in source:
            return name, []
        return name, unretried_server_calls(source, name)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return name, []


def scan() -> dict[str, list[int]]:
    """Map each scanned file with unretried server calls to their lines."""
    output = subprocess.check_output(["git", "ls-files", "-z", *SCANNED_ROOTS])
    names = sorted(name for name in output.decode().split("\0") if name and _scanned(name))
    return {name: lines for name, lines in map(_file_lines, names) if lines}


def check() -> list[str]:
    """Compare every scanned file's unretried server calls with the baseline."""
    return compare_with_baseline(scan(), json.loads(BASELINE.read_text()))


if __name__ == "__main__":
    if sys.argv[1:] == ["--write-baseline"]:
        counts = {name: len(lines) for name, lines in scan().items()}
        BASELINE.write_text(json.dumps(counts, indent=2, sort_keys=True) + "\n")
        sys.exit(0)
    found = check()
    for message in found:
        print(message)
    sys.exit(1 if found else 0)
