"""Guard project writes against a reviewed baseline; reject new and stale triples.

Unresolved-call checks cover store/*_store receivers and resolved store declarations.
"""

import ast
import json
import re
from collections import defaultdict, deque
from contextlib import ExitStack
from functools import cache
from itertools import product
from pathlib import Path

import pytest

from omnigent.db.db_models import ConversationBase, OmnigentBase
from omnigent.planes.routes import PROJECT_SERVED_NOW, record_route_planes, route_identity
from omnigent.server import session_live_state
from tests.server.test_route_planes import _build_route_app

ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = Path(__file__).with_name("plane_write_policy.json")
ALLOWLIST_PATH = Path(__file__).with_name("plane_write_allowlist.txt")
SESSION_LIFESPAN = "omnigent.server.app:create_app._lifespan"
DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
SQL_WRITES = {"insert", "update", "delete", "add", "add_all", "merge", "bulk_save_objects"}
SQL_SESSIONS = {"sqlalchemy.orm.Session", "sqlalchemy.orm.session.Session"}
SQL_CONSTRUCTORS = {
    f"sqlalchemy.{module}{operation}"
    for module, operations in (
        ("", ("insert", "update", "delete")),
        ("dialects.postgresql.", ("insert",)),
        ("dialects.sqlite.", ("insert",)),
        ("dialects.mysql.", ("insert",)),
    )
    for operation in operations
}
SQL_TABLE = r"(?i)\b(?:(?:INSERT|MERGE)\s+INTO|UPDATE|DELETE\s+FROM)\s+[\"`\[]?(\w+)"
CALL_LIMIT = (
    "Unresolved-call checks cover store/*_store receivers and resolved store declarations."
)
BASELINE = "Project writes use a reviewed baseline: add new triples and remove stale triples."


def _words(value):
    """Read wrapped method-name groups."""
    return (value if isinstance(value, str) else " ".join(value)).split()


def _annotation(node):
    """Parse quoted type annotations."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return ast.parse(node.value, mode="eval").body
    return node


def _body(node, *, session=False):
    """Walk a lexical body, selecting session startup branches."""
    children = ast.iter_child_nodes(node)
    if session and isinstance(node, ast.If):
        branches = {"plane == 'project'": node.orelse, "plane != 'project'": node.body}
        children = iter(branches.get(ast.unparse(node.test), children))
    for child in children:
        yield child
        if not isinstance(child, DEFINITIONS):
            yield from _body(child, session=session)


class WriteInventory:
    def __init__(self, policy):
        self.policy = policy
        policy["receivers"] = {
            name: _words(targets)
            for names, targets in policy["receivers"].items()
            for name in names.split()
        }
        self.owners = {
            table.name: "project"
            if any(column.name == "project_id" for column in table.columns)
            else "session"
            for base in (OmnigentBase, ConversationBase)
            for table in base.metadata.tables.values()
        }
        self.owners.update(dict.fromkeys(policy["project_scopes"], "scoped"))
        self.owners.update(
            {
                table: owner
                for owner, tables in policy["ownership_exceptions"].items()
                for table in tables.split()
            }
        )
        policy["type_preserving_calls"] = _words(policy["type_preserving_calls"])
        self.nodes, self.parents, self.files = {}, {}, {}
        self.bindings = defaultdict(lambda: defaultdict(list))
        self.classes, self.resolving, self.tables = set(), set(), {}
        self.synthetic = {}
        for name in ("canonical", "resolve", "calls", "direct_writes", "scopes", "effects"):
            setattr(self, name, cache(getattr(self, name)))
        for stores in policy["implementations"].values():
            for store in _words(stores):
                self.load(store.split(":")[0])

    def load(self, module):
        """Index a local module on demand."""
        if module in self.nodes or not module.startswith("omnigent"):
            return
        path = ROOT.joinpath(*module.split("."))
        path = (
            path.with_suffix(".py") if path.with_suffix(".py").is_file() else path / "__init__.py"
        )
        if path.is_file():
            self._index(ast.parse(path.read_text()), module, "", path)

    def _index(self, node, module, qualname, path):
        """Record definitions, imports, bindings and model tables."""
        scope = module + (":" + qualname if qualname else "")
        self.nodes[scope], self.files[scope] = node, path
        for child in _body(node):
            if isinstance(child, DEFINITIONS):
                target = module + ":" + f"{qualname}.{child.name}".strip(".")
                self.parents[target] = scope
                self.bindings[scope][child.name].append(target)
                if isinstance(child, ast.ClassDef):
                    self.classes.add(target)
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    child.returns = _annotation(child.returns)
                self._index(child, module, target.split(":")[1], path)
                for value in self.bindings[target].get("__tablename__", []):
                    self.tables[target] = ast.literal_eval(value)
            elif isinstance(child, ast.ImportFrom) and child.module:
                prefix = module.split(".")[: -child.level] if child.level else []
                imported = ".".join([*prefix, child.module])
                for alias in child.names:
                    self.bindings[scope][alias.asname or alias.name].append(
                        imported + "." + alias.name
                    )
            elif isinstance(child, ast.Import):
                for alias in child.names:
                    self.bindings[scope][alias.asname or alias.name.split(".")[0]].append(
                        alias.name if alias.asname else alias.name.split(".")[0]
                    )
            elif isinstance(child, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                if isinstance(child, ast.AnnAssign):
                    self.bindings[scope][ast.unparse(child.target)].append(
                        _annotation(child.annotation)
                    )
                for target in child.targets if isinstance(child, ast.Assign) else [child.target]:
                    pairs = [(target, child.value)]
                    if isinstance(target, (ast.Tuple, ast.List)) and isinstance(
                        child.value, (ast.Tuple, ast.List)
                    ):
                        pairs = zip(target.elts, child.value.elts, strict=False)
                    for assigned, value in pairs:
                        self.bindings[scope][ast.unparse(assigned)].append(value)
            elif isinstance(child, (ast.For, ast.AsyncFor, ast.comprehension)):
                targets = (
                    child.target.elts
                    if isinstance(child.target, (ast.Tuple, ast.List))
                    else [child.target]
                )
                for target in targets:
                    self.bindings[scope][ast.unparse(target)].append(child.iter)
            elif isinstance(child, ast.arg) and child.annotation:
                self.bindings[scope][child.arg].append(_annotation(child.annotation))
            elif isinstance(child, ast.withitem) and child.optional_vars:
                self.bindings[scope][ast.unparse(child.optional_vars)].append(child.context_expr)

    def canonical(self, name):
        """Follow imports and reexports to a qualified definition."""
        if name in self.nodes:
            return name
        parts = name.split(".")
        for position in range(len(parts) - 1, 0, -1):
            module = ".".join(parts[:position])
            self.load(module)
            candidate = module + ":" + ".".join(parts[position:])
            if candidate in self.nodes:
                return candidate
            rest = parts[position:]
            for imported in self.bindings[module].get(rest[0], []):
                if isinstance(imported, str) and imported != name:
                    resolved = self.canonical(imported)
                    return resolved + ("." + ".".join(rest[1:]) if len(rest) > 1 else "")
        return name

    def ancestors(self, receiver, visited=frozenset()):
        """Include inherited methods and constructor field bindings."""
        self.load(receiver.split(":")[0])
        result = {receiver}
        if receiver in self.classes and receiver not in visited:
            for base in self.nodes[receiver].bases:
                base = base.value if isinstance(base, ast.Subscript) else base
                if isinstance(base, ast.Name):
                    for imported in self.bindings[self.parents[receiver]].get(base.id, []):
                        if isinstance(imported, str):
                            result |= self.ancestors(
                                self.canonical(imported), visited | {receiver}
                            )
        return result

    def values(self, expressions, scope):
        """Resolve values within one lexical scope."""
        return set().union(*(self.resolve(value, scope) for value in expressions))

    def resolve(self, expression, scope):
        """Cache symbol resolution while bounding recursive aliases."""
        key = (scope, expression)
        if key in self.resolving:
            return frozenset()
        self.resolving.add(key)
        result = self._resolve(expression, scope)
        self.resolving.remove(key)
        return frozenset(result)

    def _resolve(self, expression, scope):
        """Infer local callable and receiver types."""
        if expression is None:
            return set()
        if isinstance(expression, str):
            return {self.canonical(expression)}
        if isinstance(expression, ast.Name):
            hint = self.policy["scope_types"].get(scope, {}).get(expression.id)
            if hint:
                return set(_words(hint))
            if expression.id in {"self", "cls"}:
                parent = scope
                while parent in self.parents:
                    parent = self.parents[parent]
                    if parent in self.classes:
                        return set(_words(self.policy["implementations"].get(parent, parent)))
            current = scope
            while current:
                # Function closures skip enclosing class namespaces.
                if current != scope and current in self.classes:
                    current = self.parents.get(current)
                    continue
                result = self.values(self.bindings[current].get(expression.id, []), current)
                if result:
                    result = {
                        concrete
                        for item in result
                        for concrete in _words(self.policy["implementations"].get(item, item))
                    }
                    if result - {"typing.Any", "typing_extensions.Any"}:
                        return result
                current = self.parents.get(current)
            return set(self.policy["receivers"].get(expression.id, []))
        if isinstance(expression, ast.Attribute):
            result, fields = set(), set()
            for receiver in {
                ancestor
                for value in self.resolve(expression.value, scope)
                for ancestor in (
                    {value}
                    if value + "." + expression.attr in self.nodes
                    else self.ancestors(value)
                )
            }:
                candidate = self.canonical(receiver + "." + expression.attr)
                result.add(candidate)
                if expression.attr == "__table__" and receiver in self.tables:
                    result.add(receiver)
                if receiver in self.classes:
                    for owner in (receiver, receiver + ".__init__"):
                        for value in self.bindings[owner].get(
                            "self." + expression.attr, []
                        ) + self.bindings[owner].get(expression.attr, []):
                            if isinstance(value, str) and value in self.nodes:
                                continue
                            fields |= self.resolve(value, owner)
                if candidate in self.nodes:
                    definition = self.nodes[candidate]
                    if any(
                        ast.unparse(item) == "property"
                        for item in getattr(definition, "decorator_list", [])
                    ):
                        result |= self.resolve(definition.returns, candidate)
            if not fields - {"typing.Any", "typing_extensions.Any"}:
                result |= set(self.policy["receivers"].get(expression.attr, []))
            return result | fields
        if isinstance(expression, ast.Call):
            if ast.unparse(expression.func) == "getattr" and len(expression.args) >= 2:
                if isinstance(expression.args[1], ast.Constant) and isinstance(
                    expression.args[1].value, str
                ):
                    attribute = self.synthetic.setdefault(
                        id(expression),
                        ast.Attribute(expression.args[0], expression.args[1].value, ast.Load()),
                    )
                    return self.resolve(attribute, scope)
                receivers = self.resolve(expression.args[0], scope)
                return {site for site in self.nodes if site.rsplit(".", 1)[0] in receivers}
            targets = self.resolve(expression.func, scope)
            result = targets & (self.classes | SQL_SESSIONS)
            for target in targets - self.classes:
                result |= self.resolve(getattr(self.nodes.get(target), "returns", None), target)
                result |= set(_words(self.policy["returns"].get(target, [])))
            for target in targets & self.classes:
                method = target + ".__call__"
                result |= self.resolve(getattr(self.nodes.get(method), "returns", None), method)
            if (
                targets & SQL_CONSTRUCTORS
                or ast.unparse(expression.func).split(".")[-1]
                in self.policy["type_preserving_calls"]
            ):
                result |= self.values(expression.args, scope)
                if isinstance(expression.func, ast.Attribute):
                    result |= self.resolve(expression.func.value, scope) - SQL_SESSIONS
            return result
        if isinstance(expression, ast.Constant):
            return set()
        return self.values(ast.iter_child_nodes(expression), scope)

    def calls(self, scope):
        """Follow calls, passed callbacks and registered tool dispatchers."""
        edges, unresolved = set(self.policy["callbacks"].get(scope, [])), set()
        for node in _body(self.nodes[scope], session=True):
            if not isinstance(node, ast.Call):
                continue
            targets = self.resolve(node.func, scope)
            edges |= {
                target + ".__init__"
                for target in targets & self.classes
                if target + ".__init__" in self.nodes
            }
            for argument in [*node.args, *(item.value for item in node.keywords)]:
                targets |= self.resolve(argument, scope) - self.classes
            edges |= targets & self.nodes.keys() - self.classes
            for reference in [node.func, *node.args, *(item.value for item in node.keywords)]:
                if not isinstance(reference, (ast.Name, ast.Attribute)):
                    continue
                receiver = (
                    ast.unparse(reference.value) if isinstance(reference, ast.Attribute) else ""
                )
                resolved = self.resolve(reference, scope) & self.nodes.keys()
                declarations = {
                    target for target in resolved if self.store_declaration(target, receiver)
                }
                if ((receiver.endswith("_store") or receiver == "store") and not resolved) or (
                    declarations and not resolved - declarations
                ):
                    unresolved.add(
                        f"{scope} {self.files[scope].relative_to(ROOT)}:{node.lineno}: "
                        f"{ast.unparse(reference)}"
                    )
        for module, registry in self.policy["dispatchers"].get(scope, []):
            self.load(module)
            for binding, values in self.bindings[module].items():
                if binding == registry or binding.startswith(registry + "["):
                    for value in values:
                        for reference in ast.walk(value):
                            if isinstance(reference, (ast.Name, ast.Attribute)):
                                edges |= (
                                    self.resolve(reference, module)
                                    & self.nodes.keys() - self.classes
                                )
        return edges, unresolved

    def store_declaration(self, target, receiver):
        """A protocol or abstract store method needs a concrete implementation."""
        parent = self.parents.get(target, "")
        if parent not in self.classes or not (
            parent.endswith("Store") or receiver == "store" or receiver.endswith("_store")
        ):
            return False
        return bool(
            self.values(self.nodes[parent].bases, self.parents[parent])
            & {"typing.Protocol", "typing_extensions.Protocol"}
        ) or any(
            "abc.abstractmethod" in self.resolve(item, target)
            for item in getattr(self.nodes[target], "decorator_list", [])
        )

    def origins(self, expression, scope, visited=frozenset()):
        """Walk an expression and its local bindings without following alias cycles."""
        yield expression
        if isinstance(expression, ast.Name):
            if expression.id in visited:
                return
            visited = visited | {expression.id}
            children = self.bindings[scope].get(expression.id, [])
        else:
            children = ast.iter_child_nodes(expression)
        for child in children:
            if isinstance(child, ast.AST):
                yield from self.origins(child, scope, visited)

    def direct_writes(self, scope):
        """Find SQL mutations and ORM row assignments in an implementation."""
        tables, unresolved = set(), set()
        for node in _body(self.nodes[scope], session=True):
            expressions = []
            if isinstance(node, ast.Call):
                sql = {
                    name
                    for name in self.resolve(node.func, scope)
                    if name.startswith("sqlalchemy.")
                }
                operation = ast.unparse(node.func).rsplit(".", 1)
                if sql & SQL_CONSTRUCTORS or (
                    operation[-1] in SQL_WRITES
                    and (
                        any(name.rsplit(".", 1)[0] in SQL_SESSIONS for name in sql)
                        or operation[0] in {"session", "db_session"}
                    )
                ):
                    expressions = node.args[:1]
                if (
                    isinstance(node.func, ast.Attribute)
                    and operation[-1] in {"insert", "update", "delete"}
                    and any(
                        isinstance(part, ast.Attribute) and part.attr in {"query", "__table__"}
                        for part in self.origins(node.func.value, scope)
                    )
                ):
                    expressions = [node.func.value]
                if any(name.endswith(".text") for name in sql):
                    for argument in [
                        *node.args,
                        *(item.value for item in node.keywords if item.arg == "text"),
                    ]:
                        if isinstance(argument, ast.Constant):
                            tables.update(re.findall(SQL_TABLE, str(argument.value)))
                if any(item.arg == "project_id" for item in node.keywords):
                    models = self.resolve(node, scope) & self.tables.keys()
                    tables.update(
                        table + "[project_id]"
                        for model in models
                        if (table := self.tables[model]) + "[project_id]" in self.owners
                    )
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                expressions = [node.value]
                if node.attr == "project_id":
                    tables.update(
                        table + "[project_id]"
                        for model in self.resolve(node.value, scope) & self.tables.keys()
                        if (table := self.tables[model]) + "[project_id]" in self.owners
                    )
            if expressions:
                models = self.values(expressions, scope) & self.tables.keys()
                tables.update(self.tables[model] for model in models)
                if not models and isinstance(node, ast.Call):
                    unresolved.add(
                        f"{scope}:{node.lineno}: unresolved SQL write {ast.unparse(node)}"
                    )
        return tables, unresolved

    def scopes(self, scope):
        """Carry reserved IDs and project assignments along each call chain."""
        tables = {
            table
            for table, prefixes in self.policy["project_scopes"].items()
            if scope.startswith(tuple(prefixes))
        }
        if scope not in self.nodes:
            return tables
        for node in _body(self.nodes[scope], session=True):
            if not isinstance(node, ast.Call):
                continue
            project_argument = any(
                item.arg == "project_id" and ast.unparse(item.value) != "None"
                for item in node.keywords
            )
            for target in self.resolve(node.func, scope):
                tables.update(_words(self.policy["scope_functions"].get(target, [])))
                if project_argument:
                    effects = self.effects(target) | {self.tables.get(target)}
                    tables.update(table for table in effects if self.owners.get(table) == "scoped")
        return tables

    def effects(self, scope):
        """Derive tables through implementation calls and transaction callbacks."""
        tables, pending, visited = set(), [scope], set()
        while pending:
            target = pending.pop()
            if target in visited or target not in self.nodes:
                continue
            visited.add(target)
            tables.update(self.direct_writes(target)[0])
            pending.extend(self.calls(target)[0] - visited)
        return tables

    def owner(self, table, chain, project_scope=()):
        """Prefer fixed session namespaces; otherwise classify project scope."""
        owner = self.owners.get(table, "unresolved")
        if owner != "scoped":
            return owner
        session = tuple(self.policy["session_scopes"][table])
        if chain[-1].startswith(session):
            return "session"
        if table in project_scope or any(
            name.startswith(tuple(self.policy["project_scopes"][table])) for name in chain
        ):
            return "project"
        return "session" if any(name.startswith(session) for name in chain) else "unresolved"

    def describe(self, entry, chain, table, owner="project"):
        """Locate a project write for an actionable failure."""
        site = chain[-1]
        location = (
            f"{self.files[site].relative_to(ROOT)}:{self.nodes[site].lineno}"
            if site in self.nodes
            else "removed writer"
        )
        return f"{entry}\n  {' -> '.join(chain)}\n  {location}: table={table} owner={owner}"

    def inventory(self, entries):
        """Collect implementation writes for each session caller."""
        found, diagnostics, unresolved = set(), {}, set()
        for entry, endpoint in sorted(entries):
            queue, visited = deque([(endpoint, (endpoint,))]), set()
            while queue:
                scope, chain = queue.popleft()
                self.load(scope.split(":")[0])
                project_scope = frozenset().union(*(self.scopes(name) for name in chain))
                if (scope, project_scope) in visited or scope.startswith(
                    "omnigent.planes.http_client:"
                ):
                    continue
                visited.add((scope, project_scope))
                if scope not in self.nodes:
                    unresolved.add(f"{entry}: unresolved entry {scope}")
                    continue
                tables, unknown = self.direct_writes(scope)
                unresolved |= {f"{entry}: {item}" for item in unknown}
                for table in tables:
                    owner = self.owner(table, chain, project_scope)
                    if owner == "unresolved":
                        unresolved.add(self.describe(entry, chain, table, owner=owner))
                    if owner == "project":
                        # Each caller must justify its own exception for a shared writer.
                        triple = (entry, scope, table)
                        found.add(triple)
                        diagnostics[triple] = self.describe(entry, chain, table)
                edges, unknown = self.calls(scope)
                unresolved |= {f"{entry}: {item}" for item in unknown}
                for target in sorted(edges):
                    queue.append((target, (*chain, target)))
        return found, diagnostics, unresolved

    def worker_entries(self):
        """Collect session worker and startup entry points."""
        return {
            (f"worker/hook [{identity}]", identity)
            for identity in (*self.policy["session_workers"], SESSION_LIFESPAN)
        }

    def check(self, entries, allowed):
        """Require explicit review of new writes and removal of stale exceptions."""
        actual, diagnostics, unresolved = self.inventory(entries)
        assert not unresolved, (
            BASELINE
            + "\n"
            + CALL_LIMIT
            + "\nUnresolved writes/calls:\n"
            + "\n".join(sorted(unresolved))
        )
        assert actual == allowed, "\n".join(
            [
                BASELINE,
                CALL_LIMIT,
                "New session-plane project writes:",
                *(diagnostics[item] for item in sorted(actual - allowed)),
                "Stale allowlist entries (remove them):",
                *(
                    self.describe(entry, (site,), table)
                    for entry, site, table in sorted(allowed - actual)
                ),
            ]
        )


def test_model_ownership_rejects_unknown_tables():
    inventory = WriteInventory(json.loads(POLICY_PATH.read_text()))
    chain = ("ownership_check",)
    assert inventory.owner("project_tickets", chain) == "project"
    assert inventory.owner("projects", chain) == "project"
    assert inventory.owner("omnigent_conversation_metadata", chain) == "session"
    assert inventory.owner("unregistered_records", chain) == "unresolved"


@pytest.mark.parametrize(
    ("mutation", "body", "message"),
    [
        (
            "added",
            "database.add(SqlProject()); database.add(SqlProjectIdentity())",
            "New session-plane",
        ),
        ("removed", "pass", "Stale allowlist"),
        ("protocol", "...", "Unresolved writes/calls"),
        ("alias", "database.execute(pg_insert(SqlProject))", "New session-plane"),
        ("class_scope", "database.execute(delete(SqlProject))", "New session-plane"),
        (
            "lifespan",
            "database.execute(delete(SqlProject)); ghost_store.delete_project()",
            "Unresolved writes/calls",
        ),
        (
            "local_aliases",
            "query = database.query(SqlProject); query.delete(); "
            "table = SqlProjectIdentity.__table__; database.execute(table.delete())",
            "New session-plane",
        ),
        (
            "text_keyword",
            'database.execute(text(text="DELETE FROM projects"))',
            "New session-plane",
        ),
    ],
    ids=[
        "added",
        "removed",
        "protocol",
        "alias",
        "class_scope",
        "lifespan",
        "local_aliases",
        "text_keyword",
    ],
)
def test_implementation_effects(mutation, body, message):
    module = "omnigent.server.app" if mutation == "lifespan" else "omnigent.ownership_fixture"
    policy = json.loads(POLICY_PATH.read_text())
    policy["session_workers"] = []
    for key in ("implementations", "receivers", "callbacks"):
        policy[key] = {}
    if mutation != "protocol":
        policy["implementations"][module + ":ProjectRepository"] = module + ":ConcreteStore"
    source = f"""
from typing import Protocol
from sqlalchemy import delete, text
from sqlalchemy.orm import Session as Database
from sqlalchemy.dialects.postgresql import insert as pg_insert
from omnigent.db.db_models import SqlProject, SqlProjectIdentity
class ProjectRepository(Protocol):
    def write(self): ...
class ConcreteStore(ProjectRepository):
    def delete(self): pass
    def write(self):
        def transaction(database: Database):
            {body}
        run_transaction(transaction)
def route(store: ProjectRepository):
    run_in_thread(store.write)
def create_app():
    def _lifespan(database: Database):
        {body}
"""
    inventory = WriteInventory(policy)
    inventory._index(ast.parse(source), module, "", ROOT / "ownership_fixture.py")
    allowed = {(module + ":route", module + ":ConcreteStore.write.transaction", "projects")}
    if mutation not in {"added", "removed"}:
        allowed = set()
    entries = {(module + ":route", module + ":route")}
    if mutation == "lifespan":
        entries = inventory.worker_entries()
        actual, _, unresolved = inventory.inventory(entries)
        assert (f"worker/hook [{SESSION_LIFESPAN}]", SESSION_LIFESPAN, "projects") in actual
        assert any("ghost_store.delete_project" in item for item in unresolved)
    if mutation in {"added", "local_aliases"}:
        actual, _, unresolved = inventory.inventory(entries)
        tables = (
            {"project_identities"} if mutation == "added" else {"projects", "project_identities"}
        )
        assert not unresolved
        assert actual - allowed == {
            (module + ":route", module + ":ConcreteStore.write.transaction", table)
            for table in tables
        }
        assert not allowed - actual
    with pytest.raises(AssertionError, match=message):
        inventory.check(entries, allowed)


def test_session_project_write_ownership(db_uri, tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIGENT_DEVICE_GRANT_ENABLED", "1")
    monkeypatch.setenv("OMNIGENT_DEVICE_CLIENT_SECRET", "route-inventory")
    policy = json.loads(POLICY_PATH.read_text())
    entries = set()
    with ExitStack() as cleanup:
        cleanup.callback(session_live_state.configure, None)
        for source, plane in product(("accounts", "oidc"), ("session", "project")):
            app = _build_route_app(db_uri, tmp_path / source / plane, source, plane=plane)
            cleanup.callback(app.state.factory.close)
            for route in record_route_planes(app.routes):
                identity = route_identity(route.route)
                if identity.endswith(".project_plane_only") or not identity.startswith(
                    "omnigent."
                ):
                    continue
                if plane == "project":
                    assert identity in PROJECT_SERVED_NOW or route.path == "/health"
                elif identity not in PROJECT_SERVED_NOW:
                    entries.update(
                        (f"{method} {route.path} [{identity}]", identity)
                        for method in route.methods
                    )
        inventory = WriteInventory(policy)
        entries.update(inventory.worker_entries())
        allowed = {
            tuple(line.split(" | "))
            for line in ALLOWLIST_PATH.read_text().splitlines()
            if line and not line.startswith("#")
        }
        inventory.check(entries, allowed)
