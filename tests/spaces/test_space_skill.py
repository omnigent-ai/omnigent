"""The ``space`` framework skill: what the short sys_space_* descriptions point agents to."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from omnigent.automations_availability import without_space_tools
from omnigent.spec.skill_sources import FRAMEWORK_SKILLS_DIR, framework_skills
from omnigent.spec.types import AgentSpec, ToolGroupsConfig
from omnigent.tools.builtins.spaces import SPACE_TOOL_NAMES, SPACE_TOOLS

SKILL_DIR = FRAMEWORK_SKILLS_DIR / "space"
SKILL = SKILL_DIR / "SKILL.md"
SDK_REFERENCE = SKILL_DIR / "references" / "sdk.md"
EXAMPLE_PAGE = SKILL_DIR / "references" / "example-page.html"
REPO_ROOT = Path(__file__).resolve().parents[2]
SDK_TYPES = REPO_ROOT / "web" / "src" / "spaces" / "sdk" / "omnigentSdkTypes.ts"
SPACE_PROTOCOL = SDK_TYPES.with_name("spaceProtocol.ts")


def _skills(spec: AgentSpec, *, workflows: bool) -> set[str]:
    return {skill.name for skill in framework_skills(spec, workflows_enabled=workflows)}


def test_the_skill_comes_with_the_space_tool_group_not_with_workflows() -> None:
    spec = AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(journal=False, memory=False))
    assert _skills(spec, workflows=False) == {"space"}
    assert _skills(
        AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(memory=False)), workflows=True
    ) == {
        "space",
        "workflow",
        "save-workflow",
    }
    assert "space" not in _skills(without_space_tools(spec), workflows=True)
    [skill] = [s for s in framework_skills(spec, workflows_enabled=False) if s.name == "space"]
    # Agent-facing: it never shows in the composer's slash menu.
    assert skill.user_invocable is False
    assert "Space action" in skill.description


def _skill_text() -> str:
    """SKILL.md and every file it points to, so a name counts wherever the guidance lives."""
    text_suffixes = {".md", ".html", ".js", ".css", ".json", ".py"}
    return "\n".join(
        path.read_text()
        for path in sorted(SKILL_DIR.rglob("*"))
        if path.is_file() and path.suffix in text_suffixes
    )


def test_the_skill_names_only_tools_that_exist_and_the_exact_watch_signatures() -> None:
    text = _skill_text()
    named = set(re.findall(r"sys_space_[a-z_]+", text))
    assert named <= SPACE_TOOL_NAMES, named - SPACE_TOOL_NAMES
    assert {"sys_space_describe", "sys_space_action_update", "sys_space_records"} <= named
    assert "watch: OmnigentWatch;" in SDK_REFERENCE.read_text()


def test_the_template_reference_uses_only_options_the_tools_take() -> None:
    text = (SKILL_DIR / "references" / "templates.md").read_text()
    schemas = {tool.name(): tool().get_schema() for tool in SPACE_TOOLS}
    create = schemas["sys_space_create"]["function"]["parameters"]["properties"]
    assert "`as_template`" in text and create["as_template"]["type"] == "boolean"
    assert "`sys_space_publish`" in text  # Named to say the agent doesn't call it.
    assert set(re.findall(r"sys_space_[a-z_]+", text)) <= SPACE_TOOL_NAMES


def test_every_reference_the_skill_names_exists() -> None:
    named = set(re.findall(r"references/[A-Za-z0-9_.-]+", SKILL.read_text()))
    assert named == {
        "references/sdk.md",
        "references/revisions.md",
        "references/design.md",
        "references/example-page.html",
        "references/templates.md",
        "references/local-preview.md",
    }
    for name in named:
        assert (SKILL_DIR / name).is_file(), name


_EXAMPLE_HARNESS = """
const fs = require("node:fs");
const vm = require("node:vm");
const flush = () => new Promise((resolve) => setImmediate(resolve));
const elements = {};
const element = (id) =>
  (elements[id] ??= {
    id, textContent: "", disabled: false, value: "", className: "", dataset: {},
    listeners: {},
    addEventListener(type, listener) { this.listeners[type] = listener; },
    replaceChildren(...children) { this.children = children; },
  });
const document = {
  getElementById: element,
  createElement: (tag) => ({ tagName: tag, textContent: "", className: "", dataset: {} }),
};
// Every agent.watch call, with its options; disposed watches receive nothing.
const watches = [];
const requests = [];
const client = {
  data: { collection: () => ({ watch: () => ({ dispose() {} }), create: async () => ({}) }) },
  agent: {
    watch: (listener, options) => {
      const watch = { listener, options, disposed: false, dispose() { this.disposed = true; } };
      watches.push(watch);
      return watch;
    },
    request: () => new Promise((resolve, reject) => requests.push({ resolve, reject })),
  },
};
const sandbox = {
  document,
  window: { omnigent: { connect: async () => client, isOmnigentError: () => false } },
  console,
};
const observed = [];
const record = (step) => observed.push({
  step, status: element("status").textContent, disabled: element("summarize").disabled,
});
const snapshot = (items) =>
  ({ status: "live", items, updatedAt: null, error: null, action: null });
// The untargeted watch: the recent-actions one, while it is still running.
const deliverRecent = (items) => {
  const watch = watches.find((item) => !item.options && !item.disposed);
  if (watch) watch.listener(snapshot(items));
};
// The watch on one requested action; throws unless a live watch names exactly that action.
const deliverFollowed = (actionId, items) => {
  const watch = watches.find((item) =>
    !item.disposed && item.options?.actionIds?.length === 1
    && item.options.actionIds[0] === actionId);
  if (!watch) throw new Error("no live watch on action " + actionId);
  watch.listener(snapshot(items));
};
const action = (id, status, requestedAt, summary = null) => ({
  id, status, action: "summarize", requestedAt, summary, reason: null, params: null,
  sessionId: null, sessionIds: [],
});
(async () => {
  vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), sandbox);
  await flush();
  // Unsorted, with an unrelated action newer than the summaries: the newest summary wins.
  const old = action("a1", "done", "2026-01-01T00:00:00Z", "Old");
  const newest = action("a3", "done", "2026-01-05T00:00:00Z", "Newest summary");
  const unrelated = {
    ...action("b9", "done", "2026-01-09T00:00:00Z", "Unrelated"),
    action: "other",
  };
  deliverRecent([unrelated, old, newest]);
  record("loaded");
  element("summarize").listeners.click();
  await flush();
  record("requesting");
  deliverRecent([old]);
  record("recent snapshot while requesting");
  requests[0].resolve({ actionId: "a2" });
  await flush();
  deliverFollowed("a2", []);
  record("requested action not listed yet");
  deliverFollowed("a2", [action("a2", "running", "2026-01-02T00:00:00Z")]);
  record("requested action running");
  // Another tab requests B; A leaves the recent actions. Following A still shows its end.
  deliverRecent([old, action("b1", "queued", "2026-01-03T00:00:00Z")]);
  deliverFollowed("a2", [action("a2", "done", "2026-01-02T00:00:00Z", "S")]);
  record("requested action done after leaving the recent list");
  deliverRecent([old]);
  record("recent snapshot after the request ended");
  element("summarize").listeners.click();
  await flush();
  requests[1].reject(new Error("boom"));
  await flush();
  record("request rejected");
  deliverRecent([old, action("a2", "done", "2026-01-02T00:00:00Z", "S")]);
  record("snapshot after a rejected request");
  console.log(JSON.stringify(observed));
})().catch((error) => { console.error(error); process.exit(1); });
"""


def test_the_example_page_has_one_status_source_while_following_a_request(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is needed to run the example page's script")
    script = re.search(r"<script>(.*)</script>", EXAMPLE_PAGE.read_text(), re.DOTALL)
    assert script is not None
    (tmp_path / "example.js").write_text(script.group(1))
    (tmp_path / "harness.js").write_text(_EXAMPLE_HARNESS)
    result = subprocess.run(
        [node, "harness.js", "example.js"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    observed = {step["step"]: step for step in json.loads(result.stdout)}
    assert observed["loaded"] == {
        "step": "loaded",
        "status": "done: Newest summary",
        "disabled": False,
    }
    # While a request is in flight, the recent-actions snapshot is not used.
    for step in (
        "requesting",
        "recent snapshot while requesting",
        "requested action not listed yet",
    ):
        assert observed[step]["status"] == "Requesting…", step
        assert observed[step]["disabled"] is True, step
    assert observed["requested action running"] == {
        "step": "requested action running",
        "status": "running…",
        "disabled": True,
    }
    # A leaves the recent list, but the watch on A still reports its end and re-enables Summarize.
    assert observed["requested action done after leaving the recent list"] == {
        "step": "requested action done after leaving the recent list",
        "status": "done: S",
        "disabled": False,
    }
    assert observed["recent snapshot after the request ended"]["status"] == "done: S"
    # A failed request keeps its error; no later snapshot replaces it.
    assert observed["request rejected"] == {
        "step": "request rejected",
        "status": "Could not request it: boom",
        "disabled": False,
    }
    assert observed["snapshot after a rejected request"]["status"] == "Could not request it: boom"


# -- The pending-write pattern in the SDK reference ----------------------------------------------

_PENDING_WRITE_HEADING = "### Showing a write before it is saved"

_PENDING_WRITE_HARNESS = """
const fs = require("node:fs");
const vm = require("node:vm");
const flush = () => new Promise((resolve) => setImmediate(resolve));
let seed = 0;
const drawn = [];
const errors = [];
const listeners = [];
const creates = [];
const crypto = { getRandomValues: (out) => { out[0] = ++seed; return out; } };
const ideas = {
  watch(listener) { listeners.push(listener); return { dispose() {} }; },
  create(value, options) {
    const { id, idempotencyKey } = options;
    return new Promise((resolve, reject) =>
      creates.push({ id, idempotencyKey, value, resolve, reject }));
  },
};
const sandbox = {
  crypto,
  ideas,
  drawRows: (rows) => drawn.push(rows.map((row) => ({ ...row }))),
  showError: (message, retry) => errors.push({ message, retry }),
  console,
};
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), sandbox);
const item = (id) => ({ id, value: { title: "T" }, version: "v1" });
const push = (items, cached, status = "live") =>
  listeners.forEach((listener) =>
    listener({ status, items, nextCursor: null, updatedAt: null, error: null,
      ...(cached ? { cached: true } : {}) }));
const last = () => drawn[drawn.length - 1];
const rows = (key) => last().filter((row) => row.id === key);
const expect = (ok, message) => {
  if (!ok) { console.error(message + ": " + JSON.stringify(last())); process.exit(1); }
};
(async () => {
  await flush();
  // (a) The watch shows the record, then the create resolves.
  const pa = sandbox.addIdea("A");
  const ka = creates[0].id;
  expect(rows(ka).length === 1 && rows(ka)[0].saving === true, "a: one saving row");
  push([item(ka)]);
  expect(rows(ka).length === 1 && !("saving" in rows(ka)[0]), "a: the item's row takes over");
  creates[0].resolve({ id: ka, version: "v1" });
  await pa;
  await flush();
  expect(rows(ka).length === 1 && !("saving" in rows(ka)[0]), "a: no duplicate after resolve");
  // (b) The create resolves, then the watch shows the record.
  const pb = sandbox.addIdea("B");
  const kb = creates[1].id;
  creates[1].resolve({ id: kb, version: "v1" });
  await pb;
  await flush();
  expect(rows(kb).length === 1 && rows(kb)[0].saving === false, "b: saved row, no flicker");
  push([item(kb)]);
  expect(rows(kb).length === 1 && !("saving" in rows(kb)[0]), "b: the item's row takes over");
  // (c) Seen, then deleted, then resolve.
  const pc = sandbox.addIdea("C");
  const kc = creates[2].id;
  push([item(kc)]);
  push([]);
  expect(rows(kc).length === 1 && rows(kc)[0].saving === true, "c: saving row while unresolved");
  creates[2].resolve({ id: kc, version: "v1" });
  await pc;
  await flush();
  expect(rows(kc).length === 0, "c: no stale row for a deleted record");
  // (d) The create is rejected.
  const pd = sandbox.addIdea("D").catch(() => {});
  const kd = creates[3].id;
  creates[3].reject(Object.assign(new Error("boom"), { operationId: "op-d" }));
  await pd;
  await flush();
  expect(rows(kd).length === 0, "d: no row for an unsaved write");
  expect(errors.some((error) => error.message.includes("boom")), "d: the error is shown");
  // (e) Resolve, then one live snapshot without the record.
  const pe = sandbox.addIdea("E");
  const ke = creates[4].id;
  creates[4].resolve({ id: ke, version: "v1" });
  await pe;
  await flush();
  expect(rows(ke).length === 1 && rows(ke)[0].saving === false, "e: saved row first");
  push([item(ka)], true); // a cached page does not settle the entry
  expect(rows(ke).length === 1, "e: kept through a cached snapshot");
  push([item(ka)], false, "reconnecting"); // nor does a failed read
  expect(rows(ke).length === 1, "e: kept through a failed read");
  push([item(ka)]); // a live snapshot without ke; no further snapshot is needed
  expect(rows(ke).length === 0, "e: dropped at the first live snapshot");
  // (d, retry) The retry repeats the call: same id and value, the failed call's operation id.
  errors[0].retry();
  const retried = creates[creates.length - 1];
  expect(retried.id === kd && retried.value.title === "D" && retried.idempotencyKey === "op-d",
    "d: the retry reuses the id, the value and the operation id");
  expect(rows(kd).length === 1 && rows(kd)[0].saving === true, "d: the retry shows a saving row");
  const started = creates.length;
  errors[0].retry(); // a second click while the first retry runs starts nothing
  expect(creates.length === started, "d: a second retry starts no second write");
  retried.resolve({ id: kd, version: "v1" });
  await flush();
  push([item(ka), item(kd)]);
  expect(rows(kd).length === 1 && !("saving" in rows(kd)[0]), "d: the retried record shows once");
  expect(errors.length === 1, "d: no error after the retry succeeds");
  const ids = last().map((row) => row.id);
  expect(new Set(ids).size === ids.length, "no duplicate rows in the last draw");
  console.log("ok");
})().catch((error) => { console.error(error); process.exit(1); });
"""


def _pending_write_example_js() -> str:
    section = SDK_REFERENCE.read_text().split(_PENDING_WRITE_HEADING, 1)[1]
    match = re.search(r"```js\n(.*?)```", section, re.DOTALL)
    assert match is not None, "the pending-write section has a js example"
    return match.group(1)


def test_the_pending_write_example_shows_each_documented_ordering(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is needed to run the example's script")
    (tmp_path / "pending.js").write_text(_pending_write_example_js())
    (tmp_path / "harness.js").write_text(_PENDING_WRITE_HARNESS)
    result = subprocess.run(
        [node, "harness.js", "pending.js"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# -- Design kit parity with web/src/spaces/sdk/spaceDesignKit.ts --------------------------------

DESIGN_REFERENCE = SKILL_DIR / "references" / "design.md"
DESIGN_KIT = REPO_ROOT / "web" / "src" / "spaces" / "sdk" / "spaceDesignKit.ts"
_KIT_STYLESHEET = re.compile(r"export const SPACE_DESIGN_KIT_CSS = `(.*?)`;", re.DOTALL)
_KIT_CLASS = re.compile(r"\.(omni-[a-z][a-z0-9_-]*)")
_DOCUMENTED_CLASS = re.compile(r"(?<![\w-])(omni-[a-z][a-z0-9_-]*)")
_KIT_TOKEN = re.compile(r"(--omni-[a-z][a-z-]*)\s*:")
_DOCUMENTED_TOKEN = re.compile(r"(--omni-[a-z][a-z-]*)")


def _kit_stylesheet() -> str:
    match = _KIT_STYLESHEET.search(DESIGN_KIT.read_text())
    assert match is not None, "spaceDesignKit.ts exports SPACE_DESIGN_KIT_CSS"
    return match.group(1)


def test_the_design_reference_documents_exactly_the_kit_classes_and_tokens() -> None:
    stylesheet = _kit_stylesheet()
    document = DESIGN_REFERENCE.read_text()
    kit_classes = set(_KIT_CLASS.findall(stylesheet))
    documented_classes = set(_DOCUMENTED_CLASS.findall(document))
    assert documented_classes - kit_classes == set(), "documented but not in the kit"
    assert kit_classes - documented_classes == set(), "in the kit but not documented"
    kit_tokens = set(_KIT_TOKEN.findall(stylesheet))
    documented_tokens = set(_DOCUMENTED_TOKEN.findall(document))
    assert documented_tokens - kit_tokens == set(), "documented but not declared"
    assert kit_tokens - documented_tokens == set(), "declared but not documented"


def test_design_reference_has_a_theme_aware_illustrated_home_empty_state() -> None:
    text = DESIGN_REFERENCE.read_text()
    section = text.split("## Illustrated empty state\n", 1)[1].split("## Example\n", 1)[0]
    assert "Whenever there is nothing to show yet" in section
    assert '<section class="omni-empty" aria-labelledby="empty-title">' in section
    assert '<svg ' in section and 'aria-hidden="true"' in section
    assert 'stroke="currentColor"' in section and "var(--omni-surface)" in section
    assert '<h2 id="empty-title"' in section
    assert section.index("This is your project's Home") < section.index("Results will appear")
    assert "Your Lead builds this page" in section
    assert "keeps it up to date" in section
    assert "Ask the Lead in chat to change what it shows" in section


def test_the_example_page_uses_only_kit_classes_on_an_omni_page_body() -> None:
    classes = set(_KIT_CLASS.findall(_kit_stylesheet()))
    page = EXAMPLE_PAGE.read_text()
    assert '<body class="omni-page">' in page
    # Class names in HTML attributes, in `className =` assignments and in `class:` properties.
    used = set(
        _DOCUMENTED_CLASS.findall(" ".join(re.findall(r'class(?:Name)?\s*[=:]\s*"([^"]*)"', page)))
    )
    assert used and used <= classes, used - classes


def test_the_skill_stays_a_short_first_build_guide() -> None:
    # The SDK reference and revision declarations load on demand, not with every space turn.
    assert len(SKILL.read_bytes()) < 12_000


def test_the_tool_schemas_stay_small_and_point_to_the_skill() -> None:
    schemas = {tool.name(): tool().get_schema() for tool in SPACE_TOOLS}
    # Every turn carries these; the how-to belongs in the skill.
    assert sum(len(json.dumps(schema)) for schema in schemas.values()) < 7500
    for name in (
        "sys_space_create",
        "sys_space_revision_create",
        "sys_space_publish",
        "sys_space_action_update",
        "sys_space_records",
    ):
        assert "Load the space skill" in schemas[name]["function"]["description"], name


# -- SDK reference parity with web/src/spaces/sdk/omnigentSdkTypes.ts ---------------------------

_DECLARATION = re.compile(r"^(export )?(interface|type|const) (\w+)", re.MULTILINE)
# A string literal or a comment, whichever starts first; string contents are never comments.
_STRING_OR_COMMENT = re.compile(
    r"\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|/\*.*?\*/|//[^\n]*", re.DOTALL
)
_STRING_LITERAL = re.compile(r"\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'")


def _without_comments(text: str) -> str:
    return _STRING_OR_COMMENT.sub(lambda m: "" if m.group(0)[0] == "/" else m.group(0), text)


def _masked(text: str) -> str:
    """*text* with each string literal's contents replaced, so brackets and semicolons
    inside strings are not structure. Same length as *text*."""
    return _STRING_LITERAL.sub(
        lambda m: m.group(0)[0] + "x" * (len(m.group(0)) - 2) + m.group(0)[-1], text
    )


def _collapse(text: str) -> str:
    text = re.sub(r"\s+", "", text)
    return re.sub(r"[,;](?=[)}\]])", "", text)


def _norm(text: str) -> str:
    """Whitespace and trailing separators removed, so a wrapped signature compares equal.

    String literals keep their contents: ``"needs input"`` and ``"needsinput"`` differ.
    """
    text = re.sub(r"^export\s+", "", text.strip())
    parts: list[str] = []
    last = 0
    for literal in _STRING_LITERAL.finditer(text):
        parts.append(_collapse(text[last : literal.start()]))
        parts.append(literal.group(0))
        last = literal.end()
    parts.append(_collapse(text[last:]))
    return "".join(parts).rstrip(";,")


def _statement_end(masked: str, start: int) -> int:
    """Index of the semicolon that ends the statement at *start*, outside any brackets."""
    depth = 0
    for index in range(start, len(masked)):
        char = masked[index]
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == ";" and depth == 0:
            return index
    raise ValueError("declaration has no end")


def _split_members(clean: str, masked: str) -> list[str]:
    """The body's members, split at its top-level semicolons (structure read from *masked*)."""
    members: list[str] = []
    depth, begin = 0, 0
    for index, char in enumerate(masked):
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == ";" and depth == 0:
            members.append(clean[begin:index])
            begin = index + 1
    if clean[begin:].strip():
        members.append(clean[begin:])
    return [member for member in members if member.strip()]


def _declarations(source: str) -> dict[str, dict]:
    """Each top-level interface or type alias: its header, and its members or value."""
    clean = _without_comments(source)
    masked = _masked(clean)
    found: dict[str, dict] = {}
    for match in _DECLARATION.finditer(masked):
        kind, name = match.group(2), match.group(3)
        if kind == "interface":
            open_brace = masked.index("{", match.end())
            header = clean[match.start() : open_brace]
            depth, index = 0, open_brace
            while True:
                if masked[index] == "{":
                    depth += 1
                elif masked[index] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                index += 1
            members = [
                _member(text)
                for text in _split_members(
                    clean[open_brace + 1 : index], masked[open_brace + 1 : index]
                )
            ]
        else:
            equals = masked.index("=", match.end())
            index = _statement_end(masked, equals)
            header = clean[match.start() : equals]
            members = [("value", _norm(clean[equals + 1 : index]))]
        found[name] = {
            "exported": match.group(1) is not None,
            "kind": kind,
            "header": _norm(header),
            "members": members,
            "source": clean[match.start() : index + 1],
        }
    return found


def _protocol_closure(sdk_source: str, protocol: dict[str, dict]) -> set[str]:
    """The protocol declarations the SDK types import, and those they refer to in turn."""
    imported: set[str] = set()
    for block in re.findall(r"\{([^}]*)\}\s*from\s*\"\./spaceProtocol\"", sdk_source):
        imported.update(part.strip() for part in block.split(",") if part.strip())
    closure: set[str] = set()
    pending = [name for name in imported if name in protocol]
    while pending:
        name = pending.pop()
        if name in closure:
            continue
        closure.add(name)
        for word in re.findall(r"[A-Za-z_]\w*", protocol[name]["source"]):
            if word in protocol and word not in closure:
                pending.append(word)
    return closure


def _member(text: str) -> tuple[str, str]:
    """A member's name (or its whole text, for a call signature) and its normalized text."""
    name = re.match(r"\s*(?:readonly\s+)?([A-Za-z_]\w*)\??\s*[:(<]", text)
    return (name.group(1) if name else "()", _norm(text))


def test_the_sdk_reference_matches_the_sdk_types_exactly() -> None:
    # The comparison must see a changed string literal, a changed later member, and comment
    # delimiters or semicolons that sit inside a string literal.
    assert _norm('kind: "needs input";') != _norm('kind: "needsinput";')
    pair = _declarations("type Pair = { id: string; count: number };")["Pair"]
    assert pair["members"] == [("value", _norm("{ id: string; count: number }"))]
    first = _declarations('const Label = ["/* first */"] as const;')["Label"]
    second = _declarations('const Label = ["/* second */"] as const;')["Label"]
    assert first["members"] != second["members"]
    semicolon = _declarations('type Text = { sample: "x;y" };')["Text"]
    assert '"x;y"' in semicolon["members"][0][1]
    types = _declarations(SDK_TYPES.read_text())
    protocol = _declarations(SPACE_PROTOCOL.read_text())
    referenced = _protocol_closure(SDK_TYPES.read_text(), protocol)
    reference_blocks = re.findall(r"```ts\n(.*?)```", SDK_REFERENCE.read_text(), flags=re.DOTALL)
    documented: dict[str, dict] = {}
    for block in reference_blocks:
        for name, declaration in _declarations(block).items():
            assert name not in documented, f"{name} is documented twice"
            documented[name] = declaration

    exported = {name for name, declaration in types.items() if declaration["exported"]}
    assert exported <= set(documented), f"not documented: {sorted(exported - set(documented))}"
    missing = referenced - set(documented)
    assert not missing, f"referenced protocol types not documented: {sorted(missing)}"
    known = {**{name: protocol[name] for name in referenced}, **types}
    extra = sorted(set(documented) - set(known))
    assert not extra, f"not in SDK types: {extra}"
    for name, declaration in documented.items():
        expected = known[name]
        assert declaration["kind"] == expected["kind"], name
        assert declaration["header"] == expected["header"], f"{name}: header differs"
        assert sorted(declaration["members"]) == sorted(expected["members"]), (
            f"{name}: members differ; documented {sorted(declaration['members'])}, "
            f"SDK types {sorted(expected['members'])}"
        )
