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
    # The preview is run from its scripts/ directory; the old preview/ path must not return.
    reference = (SKILL_DIR / "references" / "local-preview.md").read_text()
    assert "scripts/preview.py" in reference
    assert "preview/" not in reference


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


def test_the_example_page_uses_only_kit_classes_on_an_omni_page_body() -> None:
    classes = set(_KIT_CLASS.findall(_kit_stylesheet()))
    page = EXAMPLE_PAGE.read_text()
    assert '<body class="omni-page">' in page
    # Class names in HTML attributes and in the script's `className =` assignments.
    used = set(
        _DOCUMENTED_CLASS.findall(" ".join(re.findall(r'class(?:Name)?\s*=\s*"([^"]*)"', page)))
    )
    assert used <= classes, used - classes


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
