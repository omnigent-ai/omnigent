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
retried when an enclosing function uses a name from one of those modules or is passed to
one (``wait_out_rate_limits(send)``), when it sits inside the arguments of one, or when it
sits inside a ``with`` on one or on a retrying factory, a function whose body uses one such
as ``open_daemon_client``. A helper is retried when every call of it in its file is wrapped
by one of those, or sits inside a function passed to a canonical helper. The rule matches
modules, not function names, so a new entry point added to them counts at once.

Not scanned: server-side packages, which call runners rather than the server; route
decorators; the runner's calls to its harness subprocesses or to itself (clients from
``process_manager.get_client`` and ``runner_client``), whose ``/v1`` routes aren't the
server's; and the Python SDK's calls on its own client, which sends through the transport
its caller supplies (the CLI installs ``RateLimitRetryTransport``). In the SDK, only
module-level ``httpx`` calls, which bypass that transport, are flagged.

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
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

from dev.lint._framework import _DISABLE_RE, disabled_rules_by_line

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
# Files that cannot name a retrying factory skip parsing in the pre-pass.
_MENTIONS_CANONICAL = re.compile(r"http_retry|sdk_rate_limit|server_rejection")
# Clients for the runner's harness subprocesses, or the runner itself, whose ``/v1`` routes
# are not the server's: ``await process_manager.get_client(...)`` and the like.
_LOCAL_CLIENT_FACTORIES = frozenset({"get_client", "_running_harness_client"})
_LOCAL_CLIENT_NAMES = frozenset({"runner_client"})
_REASON = re.compile(r"\s*--\s*\S")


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
    """Return names bound to canonical members, and dotted names of canonical modules."""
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
                    # ``import a.b.c as m`` binds ``m``; ``import a.b.c`` is used as ``a.b.c``.
                    modules.add(alias.asname or alias.name)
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
            dotted = _dotted(child.value)
            if dotted is not None and dotted in modules:
                return True
    return False


def _uses_in_own_scope(function: ast.AST, names: set[str], modules: set[str]) -> bool:
    """Like :func:`_uses`, but only in *function*'s own scope, lambdas included."""
    for node in _own_scope(function, into_lambdas=True):
        if isinstance(node, ast.Name) and node.id in names:
            return True
        if isinstance(node, ast.Attribute) and _dotted(node.value) in modules:
            return True
    return False


def _dotted(node: ast.AST) -> str | None:
    """``a.b.c`` for a chain of names, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return ".".join([node.id, *reversed(parts)])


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


def _bindings(function: ast.AST, name: str) -> tuple[bool, bool]:
    """Whether *function*'s own scope binds *name* to a local client, and binds it at all."""
    arguments = (
        function.args if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) else None
    )
    bound = arguments is not None and name in {
        a.arg
        for a in [
            *arguments.posonlyargs,
            *arguments.args,
            *arguments.kwonlyargs,
            arguments.vararg,
            arguments.kwarg,
        ]
        if a is not None
    }
    local = False
    for node in _own_scope(function):
        if isinstance(node, ast.Assign):
            pairs = [(target, node.value) for target in node.targets]
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            pairs = [(node.target, node.value)]
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            pairs = [(i.optional_vars, i.context_expr) for i in node.items if i.optional_vars]
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            pairs = [(node.target, None)]
        else:
            continue
        for target, value in pairs:
            if isinstance(target, ast.Name) and target.id == name:
                bound = True
                local = local or (value is not None and _calls_local_factory(value))
    return local, bound


def _own_scope(function: ast.AST, *, into_lambdas: bool = False) -> Iterator[ast.AST]:
    """Nodes in *function*'s own body, not inside the functions or classes it defines."""
    nested = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    stop = nested if into_lambdas else (*nested, ast.Lambda)
    stack = list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, stop):
            stack.extend(ast.iter_child_nodes(node))


def _calls_local_factory(node: ast.AST) -> bool:
    return any(
        isinstance(sub, ast.Call) and _call_verb(sub) in _LOCAL_CLIENT_FACTORIES
        for sub in ast.walk(node)
    )


def _to_local_client(call: ast.Call, functions: tuple[ast.AST, ...]) -> bool:
    """Whether *call* is sent on a harness or runner client, e.g. ``harness_client.post``.

    The receiver resolves to its nearest binding, so a closure uses its parent's client and
    an inner parameter or assignment of the same name shadows it.
    """
    if not (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)):
        return False
    name = call.func.value.id
    if name in _LOCAL_CLIENT_NAMES:
        return True
    for function in reversed(functions):
        local, bound = _bindings(function, name)
        if bound:
            return local
    return False


def _passed_to_canonical(tree: ast.AST, names: set[str], modules: set[str]) -> set[str]:
    """Names of functions handed to a canonical helper, e.g. ``wait_out_rate_limits(send)``."""
    passed: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _uses(node.func, names, modules)):
            continue
        for argument in [*node.args, *(kw.value for kw in node.keywords)]:
            # ``lambda: send(client)`` is a wrapped call site of ``send``, which the all-callers
            # check in _covered_functions weighs with its other call sites.
            if isinstance(argument, ast.Call) and argument.args:  # partial(send, client)
                argument = argument.args[0]
            if isinstance(argument, ast.Name):
                passed.add(argument.id)
            elif isinstance(argument, ast.Attribute) and argument.attr not in HTTP_VERBS:
                passed.add(argument.attr)
    return passed


class _Site(NamedTuple):
    """A call with its enclosing functions, and whether a retry helper or block wraps it."""

    call: ast.Call
    functions: tuple[ast.AST, ...]
    wrapped: bool


class _Context:
    def __init__(self, names: set[str], modules: set[str], factories: frozenset[str]) -> None:
        self.names = names
        self.modules = modules
        self.factories = factories
        self.decorators: set[int] = set()


def _local_callee(call: ast.Call) -> str | None:
    """The name a call targets for ``name(...)``, ``self.name(...)`` or ``cls.name(...)``."""
    if isinstance(call.func, ast.Name):
        return call.func.id
    if (
        isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id in {"self", "cls"}
    ):
        return call.func.attr
    return None


def _retrying_block(node: ast.With | ast.AsyncWith, context: _Context) -> bool:
    """Whether a ``with`` opens a canonical object or a client from a retrying factory."""
    for item in node.items:
        if _uses(item.context_expr, context.names, context.modules):
            return True
        for sub in ast.walk(item.context_expr):
            if isinstance(sub, ast.Call) and _call_verb(sub) in context.factories:
                return True
    return False


def _walk(
    node: ast.AST, functions: tuple[ast.AST, ...], in_canonical_call: bool, context: _Context
) -> Iterator[_Site]:
    """Yield each call with its enclosing functions and whether a retry wraps it."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for decorator in child.decorator_list:
                context.decorators.update(id(sub) for sub in ast.walk(decorator))
        inner = functions
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inner = (*functions, child)
        wrapped = in_canonical_call
        if isinstance(child, (ast.With, ast.AsyncWith)) and _retrying_block(child, context):
            wrapped = True
        if isinstance(child, ast.Call):
            if id(child) not in context.decorators:
                yield _Site(child, functions, in_canonical_call)
            wrapped = in_canonical_call or _uses(child.func, context.names, context.modules)
        yield from _walk(child, inner, wrapped, context)


def _covered_functions(
    tree: ast.AST, sites: list[_Site], passed: set[str], names: set[str], modules: set[str]
) -> set[int]:
    """Identities (``id``) of the function nodes whose server calls a retry covers.

    A function is covered when it lexically uses a canonical name or is passed to one. A
    helper defined in the file is also covered when it has call sites in the file and every
    one is wrapped by a retry, or sits inside a function passed to one or already covered as
    a helper. A bare mention of a canonical name does not cover a helper's callers.

    Coverage belongs to one definition, so a retrying ``Safe.fetch`` never covers an
    ``Unsafe.fetch`` in the same file. Names resolve conservatively: a function passed by
    name, or a helper found through its call sites, counts only when the file defines that
    name once.
    """
    functions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    by_name: dict[str, list[ast.AST]] = {}
    for node in functions:
        by_name.setdefault(node.name, []).append(node)
    unique = {name: nodes[0] for name, nodes in by_name.items() if len(nodes) == 1}
    passed_names = {name for name in passed if name in unique}
    # A retry inside a nested definition covers that definition, not its parent.
    direct = {id(node) for node in functions if _uses_in_own_scope(node, names, modules)}
    callers: dict[str, list[_Site]] = {}
    for site in sites:
        callee = _local_callee(site.call)
        if callee in unique:
            callers.setdefault(callee, []).append(site)
    helpers: set[int] = set()
    changed = True
    while changed:
        changed = False
        for name in sorted(set(callers) | passed_names):
            helper = id(unique[name])
            calls = callers.get(name, [])
            if helper in helpers or helper in direct or not (calls or name in passed_names):
                continue
            # A function passed to a helper is covered only if its direct calls are too.
            if all(
                site.wrapped or any(id(f) in helpers for f in site.functions) for site in calls
            ):
                helpers.add(helper)
                changed = True
    return direct | helpers


def opt_outs_without_reason(source: str) -> list[int]:
    """Lines of ``server-call-retry`` opt-outs with no ``-- <reason>`` after the rule list."""
    lines = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type != tokenize.COMMENT:
                continue
            match = _DISABLE_RE.search(token.string)
            if match is None:
                continue
            rules = {rule.strip() for rule in match.group(2).split(",")}
            if RULE_NAME in rules and not _REASON.match(token.string[match.end() :]):
                lines.append(token.start[0])
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return lines


def retrying_factories(sources: Mapping[str, str]) -> frozenset[str]:
    """Names of the functions in *sources* whose body uses a canonical name.

    A call of one of these, e.g. ``open_daemon_client(...)``, returns a client that retries.

    :param sources: Repo-relative path to Python source for each file in the scanned tree.
    :returns: The factory function names.
    """
    factories: set[str] = set()
    for path, source in sources.items():
        if _MENTIONS_CANONICAL.search(source) is None:
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        names, modules = _canonical_names(tree, _module_name(path), path)
        factories.update(
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and _uses(node, names, modules)
        )
    return frozenset(factories)


def unretried_server_calls(
    source: str, path: str, factories: frozenset[str] = frozenset()
) -> list[int]:
    """Return the first line of each server call in *source* that no retry helper covers.

    :param source: Python source of the file.
    :param path: Repo-relative path, e.g. ``"omnigent/runner/app.py"``; it decides how
        relative imports resolve and whether SDK rules apply.
    :param factories: Retrying factory names from :func:`retrying_factories`, pre-passed
        over the whole scanned tree.
    :returns: Sorted line numbers. Opt-outs that lack a reason are reported separately by
        :func:`opt_outs_without_reason`, outside the baseline count.
    """
    tree = ast.parse(source)
    names, modules = _canonical_names(tree, _module_name(path), path)
    context = _Context(names, modules, factories)
    passed = _passed_to_canonical(tree, names, modules)
    httpx_aliases = _httpx_aliases(tree)
    disabled = disabled_rules_by_line(source)
    sites = list(_walk(tree, (), False, context))
    covered = _covered_functions(tree, sites, passed, names, modules)
    lines = set()
    for call, functions, wrapped in sites:
        if wrapped or not _is_server_call(call):
            continue
        if path.startswith(SDK_ROOT) and not (
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id in httpx_aliases
        ):
            continue  # The SDK's own client sends through its caller's transport.
        if any(id(function) in covered for function in functions):
            continue
        if _to_local_client(call, functions):
            continue  # A runner-to-harness or runner-local route, not the server's.
        if RULE_NAME in disabled.get(call.lineno, ()):
            continue
        lines.add(call.lineno)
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


def _read(name: str) -> str | None:
    try:
        return Path(name).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def scan() -> dict[str, list[int]]:
    """Map each scanned file with unretried server calls to their lines."""
    return _scan()[0]


def _scan() -> tuple[dict[str, list[int]], dict[str, list[int]]]:
    """Unretried server calls, and opt-outs without a reason, per scanned file."""
    output = subprocess.check_output(["git", "ls-files", "-z", *SCANNED_ROOTS])
    names = sorted(name for name in output.decode().split("\0") if name and _scanned(name))
    sources = {name: source for name in names if (source := _read(name)) is not None}
    factories = retrying_factories(sources)
    found = {}
    reasonless = {}
    for name, source in sources.items():
        # Most modules never name a /v1 route; skip parsing them.
        if "/v1" not in source and RULE_NAME not in source:
            continue
        try:
            lines = unretried_server_calls(source, name, factories)
        except SyntaxError:
            continue
        if lines:
            found[name] = lines
        if RULE_NAME in source and (bare := opt_outs_without_reason(source)):
            reasonless[name] = bare
    return found, reasonless


def check() -> list[str]:
    """Compare every scanned file's unretried server calls with the baseline.

    An opt-out without a reason is always reported, whatever the file's grandfathered count.
    """
    found, reasonless = _scan()
    messages = [
        f"{name}:{line}: a server-call-retry opt-out needs a reason: "
        "`# custom-lint: disable=server-call-retry -- <reason>`"
        for name, lines in sorted(reasonless.items())
        for line in lines
    ]
    return messages + compare_with_baseline(found, json.loads(BASELINE.read_text()))


if __name__ == "__main__":
    if sys.argv[1:] == ["--write-baseline"]:
        counts = {name: len(lines) for name, lines in scan().items()}
        BASELINE.write_text(json.dumps(counts, indent=2, sort_keys=True) + "\n")
        sys.exit(0)
    found = check()
    for message in found:
        print(message)
    sys.exit(1 if found else 0)
