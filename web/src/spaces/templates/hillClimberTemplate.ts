// Hill climber template: one space per target metric, from picking the target to climbing it. Its
// page is fixed and draws everything from records; the space session does the work through the
// actions. The style and script are plain modern JavaScript and CSS inside template literals: keep
// them free of backticks, `${`, and unescaped backslashes.

import type { CreateSpaceRevisionRequest } from "../api/spaceApi";
import { SPACE_KIT_HELPERS } from "./templateKit";

export const HILL_CLIMBER_CLIMBS_COLLECTION = "climbs";
export const HILL_CLIMBER_SUGGESTIONS_COLLECTION = "suggestions";
export const HILL_CLIMBER_HYPOTHESES_COLLECTION = "hypotheses";
export const HILL_CLIMBER_TASKS_COLLECTION = "tasks";
export const HILL_CLIMBER_SERIES_COLLECTION = "series";

const id = (max: number) => ({ type: "string", minLength: 1, maxLength: max });
const text = (max: number) => ({ type: "string", maxLength: max });
const time = text(40);
const list = (items: Record<string, unknown>, max: number) => ({
  type: "array",
  maxItems: max,
  items,
});
const oneOf = (...values: string[]) => ({ type: "string", enum: values });
const number = { type: "number" };
const climbId = text(100);

const evidence = (max: number) =>
  list(
    {
      type: "object",
      required: ["title"],
      properties: { session_id: text(100), title: text(300), note: text(1000) },
    },
    max,
  );

// The target and everything decided about it: the metric, feasibility, plan and conversation.
export const HILL_CLIMBER_CLIMB_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["title", "stage"],
  properties: {
    title: id(200),
    description: text(4000),
    source: oneOf("suggested", "user"),
    stage: oneOf("new", "evaluating", "planned", "not_feasible", "climbing", "paused", "done"),
    evidence: evidence(20),
    metric: {
      type: "object",
      properties: {
        name: text(200),
        unit: text(40),
        direction: oneOf("lower", "higher"),
        baseline: number,
        target: number,
        how_measured: text(2000),
      },
    },
    feasibility: {
      type: "object",
      properties: {
        verdict: oneOf("feasible", "caveats", "not_feasible"),
        clear_metric: oneOf("yes", "partial", "no"),
        clear_metric_note: text(1000),
        environment: oneOf("local", "staging", "prod_only", "none"),
        environment_note: text(1000),
        checks: list(
          {
            type: "object",
            required: ["label", "status"],
            properties: {
              label: text(200),
              status: oneOf("pass", "warn", "fail"),
              note: text(1000),
            },
          },
          20,
        ),
        reasons: list(text(1000), 20),
        unblockers: list(text(1000), 20),
      },
    },
    plan: {
      type: "object",
      properties: {
        summary: text(2000),
        markdown: text(12000),
        loop: list(text(500), 20),
        budget: text(500),
        risks: list(text(500), 20),
        revision: { type: "number", minimum: 1 },
      },
    },
    feedback: list(
      {
        type: "object",
        required: ["text"],
        properties: {
          text: text(4000),
          at: time,
          by: text(200),
          kind: oneOf("feedback", "go", "context", "agent"),
        },
      },
      50,
    ),
    status_note: text(2000),
    owner_session_id: text(100),
    owner_space_id: text(100),
    stall_timer_id: id(100),
    updated_at: time,
  },
};

// A candidate target from scanning the person's sessions.
export const HILL_CLIMBER_SUGGESTION_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["title", "status"],
  properties: {
    title: id(200),
    description: text(2000),
    evidence: evidence(10),
    metric: {
      type: "object",
      properties: { name: text(200), unit: text(40), direction: oneOf("lower", "higher") },
    },
    status: oneOf("open", "picked", "dismissed", "not_feasible", "saved"),
    updated_at: time,
  },
};

// An idea to try, and what trying it did to the metric.
export const HILL_CLIMBER_HYPOTHESIS_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["climb_id", "title", "status"],
  properties: {
    climb_id: climbId,
    title: id(300),
    rationale: text(2000),
    expected: text(500),
    status: oneOf("proposed", "queued", "testing", "won", "lost", "inconclusive", "dropped"),
    source: oneOf("agent", "user"),
    order: number,
    result: text(2000),
    delta: number,
    updated_at: time,
  },
};

// A work item; approval, input and blocked tasks can wait on the person.
export const HILL_CLIMBER_TASK_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["climb_id", "title", "status"],
  properties: {
    climb_id: climbId,
    hypothesis_id: text(100),
    title: id(300),
    detail: text(4000),
    kind: oneOf("measure", "experiment", "code_change", "ship", "deploy", "analysis", "other"),
    status: oneOf(
      "todo",
      "running",
      "needs_approval",
      "needs_input",
      "blocked",
      "done",
      "failed",
      "skipped",
    ),
    ask: text(4000),
    options: list(text(200), 8),
    asked_at: time,
    response: {
      type: "object",
      required: ["decision"],
      properties: {
        decision: oneOf("approve", "reject", "answer"),
        text: text(4000),
        answer_id: id(100),
        at: time,
        by: text(200),
      },
    },
    session_id: text(100),
    result: text(4000),
    order: number,
    updated_at: time,
  },
};

// One metric's runs in order: the climbed metric (`primary`) or one that must not regress.
export const HILL_CLIMBER_SERIES_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["climb_id", "name", "points"],
  properties: {
    climb_id: climbId,
    name: id(200),
    unit: text(40),
    direction: oneOf("lower", "higher"),
    role: oneOf("primary", "guardrail"),
    baseline: number,
    target: number,
    points: list(
      {
        type: "object",
        required: ["value"],
        properties: {
          at: time,
          value: number,
          label: text(200),
          hypothesis_id: text(100),
          env: text(40),
          note: text(300),
        },
      },
      200,
    ),
    updated_at: time,
  },
};

const PAGE_STYLE = `
:root {
  color-scheme: light;
  --bg: #f6f6f4; --surface: #fcfcfb; --surface-2: #f0efec; --border: #e2e1dc;
  --text: #0b0b0b; --text-2: #52514e; --muted: #7a7974;
  --accent: #2a78d6; --accent-ink: #ffffff; --accent-soft: #e6f0fc;
  --grid: #ebeae6; --ref: #8a8984; --series-1: #2a78d6;
  --good: #0ca30c; --good-ink: #006300; --good-bg: #e8f6e8;
  --warn: #fab219; --warn-ink: #6e4a00; --warn-bg: #fff5dc;
  --serious: #ec835a; --serious-ink: #8a3a17;
  --crit: #d03b3b; --crit-ink: #a8201f; --crit-bg: #fdecec;
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --bg: #121211; --surface: #1a1a19; --surface-2: #242422; --border: #34342f;
  --text: #f0efec; --text-2: #c3c2b7; --muted: #8f8e86;
  --accent: #3987e5; --accent-ink: #ffffff; --accent-soft: #1b2a3d;
  --grid: #2b2b28; --ref: #8f8e86; --series-1: #3987e5;
  --good-ink: #6fd66f; --good-bg: #14301a;
  --warn-ink: #fbd17a; --warn-bg: #3a2e10;
  --serious-ink: #f5a582;
  --crit-ink: #ff8f8f; --crit-bg: #3a1717;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text); font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
button { font: inherit; cursor: pointer; border-radius: 6px; border: 1px solid var(--border); background: var(--surface); color: var(--text); padding: 6px 12px; }
button:hover:not(:disabled) { border-color: var(--muted); }
button:disabled { opacity: 0.55; cursor: default; }
button.primary { background: var(--accent); border-color: var(--accent); color: var(--accent-ink); font-weight: 600; }
button.link { border: none; background: none; padding: 0; color: var(--accent); }
button.danger { color: var(--crit-ink); }
button.small { padding: 3px 8px; font-size: 12px; }
input, textarea { font: inherit; color: var(--text); background: var(--surface); border: 1px solid var(--border); border-radius: 6px; padding: 7px 9px; width: 100%; }
input:disabled, textarea:disabled { opacity: 0.6; }
textarea { resize: vertical; min-height: 60px; }
input:focus, textarea:focus, button:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
h1 { font-size: 18px; margin: 0; }
h2 { font-size: 20px; margin: 0 0 4px; }
h3 { font-size: 15px; margin: 0 0 8px; }
h4 { font-size: 13px; margin: 12px 0 6px; color: var(--text-2); text-transform: uppercase; letter-spacing: 0.04em; }
p { margin: 0 0 8px; }
code { font: 12px ui-monospace, SFMono-Regular, Menlo, monospace; background: var(--surface-2); padding: 1px 4px; border-radius: 4px; }
pre { background: var(--surface-2); padding: 8px; border-radius: 6px; overflow: auto; }
pre code { background: none; padding: 0; }
.topbar { position: sticky; top: 0; z-index: 5; display: flex; align-items: center; gap: 12px; padding: 10px 18px; background: var(--surface); border-bottom: 1px solid var(--border); }
.topbar .spacer { flex: 1; }
.crumb { color: var(--text-2); font-size: 13px; max-width: 48ch; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.conn { font-size: 12px; color: var(--muted); }
main { padding: 16px 18px 40px; max-width: 1180px; margin: 0 auto; }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; margin-bottom: 14px; }
.card.attn { border-color: var(--warn); box-shadow: inset 4px 0 0 var(--warn); background: var(--warn-bg); }
.card.attn-soft { border-color: var(--warn); box-shadow: inset 4px 0 0 var(--warn); }
.grid2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 14px; align-items: start; }
.grid2 > .card { margin-bottom: 0; }
.stack > * + * { margin-top: 8px; }
.row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.muted { color: var(--muted); }
.sub { color: var(--text-2); }
.small-text { font-size: 12px; }
.error { color: var(--crit-ink); font-size: 13px; }
.t { font-weight: 600; }
.desc { color: var(--text-2); font-size: 13px; display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }
.badge { display: inline-flex; align-items: center; gap: 4px; font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 999px; background: var(--surface-2); color: var(--text-2); border: 1px solid var(--border); white-space: nowrap; }
.badge .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); }
.badge.good .dot { background: var(--good); } .badge.good { color: var(--good-ink); }
.badge.warn .dot { background: var(--warn); } .badge.warn { color: var(--warn-ink); background: var(--warn-bg); border-color: var(--warn); }
.badge.serious .dot { background: var(--serious); } .badge.serious { color: var(--serious-ink); }
.badge.crit .dot { background: var(--crit); } .badge.crit { color: var(--crit-ink); }
.badge.accent .dot { background: var(--accent); } .badge.accent { color: var(--accent); }
.spinner { display: inline-block; width: 12px; height: 12px; border: 2px solid var(--border); border-top-color: var(--accent); border-radius: 50%; animation: spin 0.9s linear infinite; vertical-align: -2px; }
@keyframes spin { to { transform: rotate(360deg); } }
.needs-pill { display: inline-flex; align-items: center; gap: 6px; background: var(--warn-bg); color: var(--warn-ink); border: 1px solid var(--warn); border-radius: 999px; padding: 3px 10px; font-weight: 600; font-size: 12px; }
.sugg-list { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 12px; }
.sugg { display: flex; flex-direction: column; gap: 6px; margin-bottom: 0; }
.sugg .actions { margin-top: auto; padding-top: 6px; }
.sugg.tried { opacity: 0.85; }
.group-title { margin: 22px 0 10px; font-size: 13px; color: var(--text-2); text-transform: uppercase; letter-spacing: 0.05em; }
.stepper { display: flex; gap: 0; margin: 12px 0 16px; }
.step { flex: 1; padding: 8px 10px; border-bottom: 3px solid var(--border); color: var(--muted); font-size: 13px; }
.step.done { border-color: var(--accent); color: var(--text-2); }
.step.current { border-color: var(--accent); color: var(--text); font-weight: 600; }
.step.failed { border-color: var(--crit); color: var(--crit-ink); font-weight: 600; }
.verdict { display: flex; gap: 10px; align-items: center; padding: 10px 12px; border-radius: 8px; margin-bottom: 10px; font-weight: 600; }
.verdict.good { background: var(--good-bg); color: var(--good-ink); }
.verdict.warn { background: var(--warn-bg); color: var(--warn-ink); }
.verdict.crit { background: var(--crit-bg); color: var(--crit-ink); }
.icon { display: inline-flex; width: 18px; height: 18px; border-radius: 50%; align-items: center; justify-content: center; font-size: 11px; font-weight: 700; color: #fff; flex: none; }
.icon.pass { background: var(--good); } .icon.warn { background: var(--warn); color: #3a2a00; } .icon.fail { background: var(--crit); }
.checks { list-style: none; padding: 0; margin: 0; }
.checks li { display: flex; gap: 8px; padding: 6px 0; border-top: 1px solid var(--border); }
.checks li:first-child { border-top: none; }
.ladder { display: flex; gap: 6px; flex-wrap: wrap; margin: 4px 0 6px; }
.ladder span { padding: 4px 10px; border-radius: 6px; border: 1px solid var(--border); font-size: 12px; color: var(--muted); }
.ladder span.on { border-color: var(--accent); background: var(--accent-soft); color: var(--text); font-weight: 600; }
.kv { display: grid; grid-template-columns: max-content 1fr; gap: 4px 14px; font-size: 13px; }
.kv dt { color: var(--muted); } .kv dd { margin: 0; }
.md > *:last-child { margin-bottom: 0; }
.md ul, .md ol { margin: 0 0 8px; padding-left: 20px; }
.md h4 { text-transform: none; letter-spacing: 0; font-size: 14px; color: var(--text); }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 14px; }
.tile { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; }
.tile .label { font-size: 12px; color: var(--muted); }
.tile .value { font-size: 22px; font-weight: 650; margin: 2px 0; font-variant-numeric: tabular-nums; }
.tile .note { font-size: 12px; color: var(--text-2); }
.bar { height: 6px; background: var(--surface-2); border-radius: 3px; overflow: hidden; margin-top: 6px; }
.bar > div { height: 100%; background: var(--series-1); border-radius: 3px; }
.chart-box { position: relative; width: 100%; }
.chart-box svg { display: block; }
.tooltip { position: absolute; pointer-events: none; background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 12px; box-shadow: 0 4px 14px rgba(0,0,0,0.12); min-width: 160px; max-width: 260px; display: none; z-index: 3; }
.tooltip .tv { font-size: 15px; font-weight: 650; }
.legend { display: flex; gap: 16px; flex-wrap: wrap; font-size: 12px; color: var(--text-2); margin-bottom: 6px; }
.legend .sw { display: inline-block; vertical-align: middle; margin-right: 6px; }
table.data { width: 100%; border-collapse: collapse; font-size: 12px; font-variant-numeric: tabular-nums; }
table.data th, table.data td { text-align: left; padding: 4px 6px; border-bottom: 1px solid var(--border); }
table.data th { color: var(--muted); font-weight: 600; }
.item { padding: 10px 0; border-top: 1px solid var(--border); }
.item:first-child { border-top: none; padding-top: 2px; }
.needs-item { background: var(--surface); border: 1px solid var(--warn); border-radius: 8px; padding: 10px 12px; margin-top: 10px; }
.badge-button { cursor: pointer; }
.badge-button:hover { text-decoration: underline; }
.needs-item.flash { animation: flash 2.4s ease-out; }
@keyframes flash { 0%, 30% { box-shadow: 0 0 0 3px var(--warn); } 100% { box-shadow: 0 0 0 0 transparent; } }
@media (prefers-reduced-motion: reduce) { .needs-item.flash { animation: none; outline: 3px solid var(--warn); } }
details > summary { cursor: pointer; color: var(--text-2); font-weight: 600; margin: 6px 0; }
.confirm { display: inline-flex; gap: 6px; align-items: center; flex-wrap: wrap; padding: 4px 8px; border-radius: 6px; background: var(--crit-bg); color: var(--crit-ink); font-size: 13px; }
.notice { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; padding: 8px 12px; border: 1px dashed var(--border); border-radius: 8px; color: var(--text-2); font-size: 13px; margin-bottom: 14px; }
.notice.demo { border-color: var(--accent); background: var(--accent-soft); color: var(--text); border-style: solid; }
`;

const PAGE_BODY = `<div class="topbar">
  <h1 class="row" style="gap:6px"><svg width="20" height="16" viewBox="0 0 20 16" aria-hidden="true"><path d="M1 15 L7 5 L10 9 L13 3 L19 15 Z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg>Hill climber</h1>
  <span id="crumb" class="crumb"></span>
  <span class="spacer"></span>
  <span id="needs-top"></span>
  <span id="conn" class="conn" role="status"></span>
</div>
<main id="main"><p class="muted">Connecting…</p></main>`;

const PAGE_SCRIPT = `
(async () => {
  "use strict";
  const OPEN = ["pending", "queued", "running", "needs_input"];
  const NEEDS = ["needs_approval", "needs_input", "blocked"];
  const COLLS = ["climbs", "suggestions", "hypotheses", "tasks", "series"];
  // The host limits serialized action params to 8 KiB; leave 128 bytes of headroom.
  const ACTION_PARAMS_BUDGET = 8192 - 128;
  const ACTION_TEXT_FIELDS = { scan_sessions: ["hint", 500], evaluate_climb: ["context", 4000], revise_plan: ["feedback", 4000], start_climb: ["note", 4000], respond_to_task: ["text", 4000] };
  const ui = { demo: false, preview: false, confirm: null, open: {} };
  const pagination = (() => {
    ${SPACE_KIT_HELPERS}
    return { watchEveryPage, mergeKnown };
  })();

  // ---------- tiny DOM helper ----------
  function h(tag, attrs, ...kids) {
    const node = document.createElement(tag);
    const a = attrs || {};
    for (const [k, v] of Object.entries(a)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = v;
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
      else if (k === "value") node.value = v;
      else if (v === true) node.setAttribute(k, "");
      else node.setAttribute(k, String(v));
    }
    if ((ui.demo || ui.preview) && a["data-omnigent-requires"]) { node.disabled = true; node.title = "Off in the example"; }
    append(node, kids);
    return node;
  }
  function append(node, kids) {
    for (const kid of kids) {
      if (kid === null || kid === undefined || kid === false) continue;
      if (Array.isArray(kid)) append(node, kid);
      else node.append(typeof kid === "object" && typeof kid.nodeType === "number" ? kid : document.createTextNode(String(kid)));
    }
  }
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  // ---------- tiny, safe Markdown ----------
  function mdInline(s) {
    return esc(s)
      .replace(/\\x60([^\\x60]+)\\x60/g, "<code>$1</code>")
      .replace(/\\*\\*([^*]+)\\*\\*/g, "<strong>$1</strong>")
      .replace(/(^|[\\s(])\\*([^*\\s][^*]*)\\*/g, "$1<em>$2</em>")
      .replace(/\\[([^\\]]+)\\]\\(([^)\\s]+)\\)/g, "$1");
  }
  function md(src, cls) {
    const lines = String(src || "").replace(/\\r/g, "").split("\\n");
    let html = "", list = null, para = [], code = null;
    const flushPara = () => { if (para.length) { html += "<p>" + mdInline(para.join(" ")) + "</p>"; para = []; } };
    const closeList = () => { if (list) { html += "</" + list + ">"; list = null; } };
    for (const line of lines) {
      if (code !== null) {
        if (/^\\x60{3}/.test(line)) { html += "<pre><code>" + esc(code.join("\\n")) + "</code></pre>"; code = null; }
        else code.push(line);
        continue;
      }
      if (/^\\x60{3}/.test(line)) { flushPara(); closeList(); code = []; continue; }
      const head = line.match(/^#{1,6}\\s+(.*)$/);
      const ul = line.match(/^\\s*[-*+]\\s+(.*)$/);
      const ol = line.match(/^\\s*\\d+[.)]\\s+(.*)$/);
      if (head) { flushPara(); closeList(); html += "<h4>" + mdInline(head[1]) + "</h4>"; }
      else if (ul || ol) {
        flushPara();
        const kind = ul ? "ul" : "ol";
        if (list !== kind) { closeList(); html += "<" + kind + ">"; list = kind; }
        html += "<li>" + mdInline((ul || ol)[1]) + "</li>";
      } else if (!line.trim()) { flushPara(); closeList(); }
      else { closeList(); para.push(line.trim()); }
    }
    if (code !== null) html += "<pre><code>" + esc(code.join("\\n")) + "</code></pre>";
    flushPara(); closeList();
    const div = document.createElement("div");
    div.className = "md" + (cls ? " " + cls : "");
    div.innerHTML = html; // every piece of text above went through esc()
    return div;
  }

  // ---------- formatting ----------
  const isNum = (x) => typeof x === "number" && isFinite(x);
  function fmt(v, unit) {
    if (!isNum(v)) return "—";
    const a = Math.abs(v);
    let s;
    if (a >= 1000) s = v.toLocaleString(undefined, { maximumFractionDigits: 0 });
    else if (a >= 100) s = v.toLocaleString(undefined, { maximumFractionDigits: 1 });
    else if (a >= 1) s = v.toLocaleString(undefined, { maximumFractionDigits: 2 });
    else s = v.toLocaleString(undefined, { maximumSignificantDigits: 3 });
    if (!unit) return s;
    return unit === "%" ? s + "%" : s + " " + unit;
  }
  function rel(iso) {
    if (!iso) return "";
    const t = Date.parse(iso);
    if (!isFinite(t)) return "";
    const d = (Date.now() - t) / 1000;
    if (d < 60) return "just now";
    if (d < 3600) return Math.round(d / 60) + "m ago";
    if (d < 86400) return Math.round(d / 3600) + "h ago";
    if (d < 86400 * 14) return Math.round(d / 86400) + "d ago";
    return new Date(t).toLocaleDateString();
  }
  function when(iso) {
    const t = Date.parse(iso || "");
    return isFinite(t) ? new Date(t).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "";
  }
  const better = (dir, a, b) => (dir === "higher" ? a > b : a < b);
  function gainPct(dir, base, val) {
    if (!isNum(base) || !isNum(val) || base === 0) return null;
    return ((dir === "higher" ? val - base : base - val) / Math.abs(base)) * 100;
  }
  const pctText = (p) => (p === null ? "" : (p >= 0 ? "▲ " : "▼ ") + Math.abs(p).toFixed(1) + "% " + (p >= 0 ? "better" : "worse"));
  function inlineMd(text, cls) {
    const span = document.createElement("div");
    span.className = cls || "desc";
    span.innerHTML = mdInline(String(text || "").replace(/\\s+/g, " ")); // mdInline escapes first
    return span;
  }
  const byCreated = (a, b) => (a.createdAt || "").localeCompare(b.createdAt || "");

  // ---------- example climb (made-up, in memory only) ----------
  const TICK = String.fromCharCode(96); // a Markdown code mark
  const DEMO_PTS = [
    [842, "Baseline"], [851, "Baseline (repeat)"], [838, "Baseline (repeat)"], [655, "Batch run lookups", "h1"], [668, "Batch run lookups (repeat)", "h1"],
    [601, "Index runs(job_id, start_time)", "h2"], [612, "Cache ACL checks", "h3"], [604, "Cache ACL checks (repeat)", "h3"], [556, "Latest run only", "h4"],
    [561, "Latest run only (repeat)", "h4"], [549, "Latest run only + tuned page size", "h4"], [563, "Stream response (try 1)", "h5"], [552, "Stream response (try 2)", "h5"],
  ];
  const DEMO_ERR = [0.12, 0.11, 0.12, 0.13, 0.12, 0.12, 0.11, 0.12, 0.12, 0.13, 0.12, 0.14, 0.13];
  const demoAt = (i) => new Date(Date.now() - (12 - i) * 9 * 3600 * 1000 - 40 * 60 * 1000).toISOString();
  const DEMO = {
    climbs: [{ id: "x", value: {
      title: "p95 latency of the ListJobs API", source: "suggested", stage: "climbing",
      description: "Three recent sessions chased slow **ListJobs** responses for accounts with many jobs. The handler fetches run history per job.",
      evidence: [{ title: "Debug slow jobs list page", note: "p95 of ~840 ms on the jobs list for large accounts" }, { title: "Profile jobs-service hot paths", note: "N+1 queries to the runs table showed up in the profile" }],
      metric: { name: "p95 latency", unit: "ms", direction: "lower", baseline: 842, target: 500, how_measured: TICK + "./bench/list_jobs.sh --jobs 2000" + TICK + " against a local service with a seeded database; 5 runs, median p95." },
      feasibility: { verdict: "feasible", clear_metric: "yes", clear_metric_note: "p95 from the local benchmark matches the prod dashboard within ~10%.", environment: "local", environment_note: "Local benchmark with seeded data; a staging deploy for the final confirmation.",
        checks: [{ label: "Repeatable runs", status: "pass", note: "Run-to-run spread ±3%." }, { label: "Iteration cost", status: "pass", note: "About 6 minutes per experiment." }, { label: "Prod confirmation", status: "warn", note: "Needs a staging deploy, which needs your approval." }] },
      plan: { revision: 2, summary: "Cut ListJobs p95 from 842 ms to 500 ms with local benchmark experiments, confirmed in staging.",
        markdown: "### Approach\\n- Measure a baseline with the local benchmark (5 runs, median p95).\\n- Try one change per experiment; keep it only if p95 drops by more than the noise (3%).\\n- Confirm the best version in staging before any PR.\\n\\n### Needs your approval\\n- Staging deploys\\n- Opening PRs",
        loop: ["Pick the top hypothesis", "Implement it on a branch", "Run the benchmark 5×", "Record the point and keep or revert"], budget: "Up to 16 experiments or 2 days; stop early at 500 ms.",
        risks: ["Caching can return stale run status", "Benchmark data may not match the shape of prod accounts"] },
      feedback: [{ text: "Also watch the error rate, it must not go up.", kind: "feedback", at: "2026-11-24T10:02:00Z" }, { text: "Added error rate as a guardrail metric.", kind: "agent", at: "2026-11-24T10:10:00Z" }, { text: "Go", kind: "go", at: "2026-11-24T10:15:00Z" }],
      status_note: "Experiment 13 of up to 16 running.", updated_at: demoAt(12) } }],
    hypotheses: [
      ["h1", "Batch the per-job run lookups into one query", "won", "Removes the N+1 query pattern seen in the profile.", "−200 ms", "p95 842 → 655 ms.", -187],
      ["h2", "Add an index on runs(job_id, start_time)", "won", "The batched query scans the runs table.", "−50 ms", "p95 655 → 601 ms.", -54],
      ["h3", "Cache job ACL checks per request", "lost", "ACL checks repeat for every job.", "−40 ms", "No change beyond noise; reverted.", 4],
      ["h4", "Return only the latest run for each job", "won", "The page shows only the latest run.", "−60 ms", "p95 601 → 549 ms.", -52],
      ["h5", "Stream the response instead of buffering", "testing", "Serializing 2,000 jobs takes ~40 ms.", "−30 ms"],
      ["h6", "Paginate on the server by default", "queued", "Most callers read only the first page.", "−150 ms"],
      ["h7", "Precompute job summaries in a side table", "proposed", "Moves work off the read path.", "−100 ms", null, null, "user"],
    ].map(([id, title, status, rationale, expected, result, delta, source], i) => ({ id, value: Object.assign({ climb_id: "x", title, status, rationale, expected, source: source || "agent", order: i + 1, updated_at: demoAt(3 + i) }, result ? { result } : {}, isNum(delta) ? { delta } : {}) })),
    tasks: [
      ["t5", "Deploy the best build (549 ms) to staging", "deploy", "needs_approval", null, { ask: "Deploy branch " + TICK + "hc/listjobs-best" + TICK + " of **jobs-service** to staging and route 5% of staging traffic to it for 30 minutes?", detail: "Confirms the local gains with staging data before opening a PR. The deploy is rolled back afterwards." }],
      ["t6", "Pick the default page size for server-side pagination", "analysis", "needs_input", "h6", { ask: "Server-side pagination changes what API clients get back by default. Which default page size should the experiment use?", options: ["50", "100", "Keep unpaginated, test with an opt-in flag"] }],
      ["t7", "Implement server-side pagination", "code_change", "blocked", "h6", { detail: "Waiting on the page size decision.", ask: "How should the pagination experiment proceed while the default page size is undecided?", options: ["Use 50 for now", "Use 100 for now", "Skip pagination"] }],
      ["t4", "Stream the response body", "experiment", "running", "h5", { detail: "Third benchmark run in progress." }],
      ["t1", "Measure the baseline (3 runs)", "measure", "done", null, { result: "Median p95 842 ms." }],
      ["t2", "Batch the per-job run lookups", "experiment", "done", "h1", { result: "Kept: −187 ms." }],
      ["t8", "Add the runs(job_id, start_time) index", "experiment", "done", "h2", { result: "Kept: −54 ms." }],
      ["t3", "Cache ACL checks", "experiment", "skipped", "h3", { result: "Reverted: no gain." }],
    ].map(([id, title, kind, status, hid, extra], i) => ({ id, value: Object.assign({ climb_id: "x", title, kind, status, order: i + 1, updated_at: demoAt(12 - i) }, hid ? { hypothesis_id: hid } : {}, extra) })),
    series: [
      { id: "s1", value: { climb_id: "x", name: "p95 latency", unit: "ms", direction: "lower", role: "primary", baseline: 842, target: 500,
        points: DEMO_PTS.map(([value, label, hid], i) => Object.assign({ at: demoAt(i), value, label, env: "local" }, hid ? { hypothesis_id: hid } : {})) } },
      { id: "s2", value: { climb_id: "x", name: "Error rate", unit: "%", direction: "lower", role: "guardrail", baseline: 0.12,
        points: DEMO_ERR.map((value, i) => ({ at: demoAt(i), value, label: DEMO_PTS[i][1], env: "local" })) } },
    ],
  };
  const demo = Object.fromEntries(COLLS.map((n) => [n, new Map((DEMO[n] || []).map((r) => {
    const at = r.value.updated_at || "2026-11-24T09:00:00Z";
    return [r.id, { id: r.id, value: r.value, version: "example", createdAt: at, updatedAt: at }];
  }))]));

  // ---------- connect ----------
  let client;
  try {
    client = await window.omnigent.connect();
  } catch (error) {
    document.getElementById("main").replaceChildren(h("p", { class: "error" }, "Could not connect to Omnigent: " + (error && error.message)));
    return;
  }
  document.documentElement.dataset.theme = client.ui.colorScheme === "dark" ? "dark" : "light";
  const canAct = () => client.can("action");
  const cols = Object.fromEntries(COLLS.map((n) => [n, client.data.collection(n)]));

  const isGate = (error) => !!error && error.code === "PERMISSION_DENIED" && /click/i.test(error.message || "");
  const definitelyRejected = (error) => !!error && ["PERMISSION_DENIED", "UNAUTHENTICATED", "INVALID_ARGUMENT", "UNSUPPORTED", "REVISION_CHANGED", "CONSTRAINT_VIOLATION", "CONFLICT", "NOT_FOUND"].includes(error.code);
  function msg(error) {
    if (!error) return "Something went wrong.";
    if (error.code === "PERMISSION_DENIED") return isGate(error) ? "That needs a fresh click. Press the button again." : (error.message || "You don't have access to do that.");
    if (error.code === "REVISION_CHANGED") return "The space was updated. Reopen it to continue.";
    if (error.code === "CONSTRAINT_VIOLATION") return error.message || "That change breaks one of the space's rules.";
    return error.message || String(error);
  }

  // ---------- state ----------
  const live = Object.fromEntries(COLLS.map((n) => [n, new Map()]));
  let store = live;
  ui.preview = client.context.preview === true;
  if (ui.preview) { ui.demo = true; store = demo; }
  const loaded = Object.fromEntries(COLLS.map((n) => [n, false]));
  const conn = Object.fromEntries(COLLS.map((n) => [n, "loading"]));
  const sigs = {};
  const fresh = new Map(); // "coll/id" -> { doc | null, until }
  const busy = new Set();
  // A request with an unknown outcome must be resolved using its original operation ID.
  const unresolved = new Map();
  const unresolvedTargets = new Map();
  const unresolvedRequests = new Map();
  const unresolvedAnswers = new Map();
  const errs = new Map();
  const drafts = {};
  const pendingCreates = {};
  const sentAnswers = new Map(); // task id -> { question, response }
  const actions = new Map();
  const tracked = [];
  const recent = [];

  let renderQueued = false;
  function scheduleRender() {
    if (renderQueued) return;
    renderQueued = true;
    setTimeout(() => { renderQueued = false; render(); }, 16);
  }

  function setLocal(name, doc) { fresh.set(name + "/" + doc.id, { doc, until: Date.now() + 15000 }); live[name].set(doc.id, doc); if (name === "climbs") invalidatePreStartRetries(live.climbs); scheduleRender(); }
  function setDeleted(name, id) { fresh.set(name + "/" + id, { doc: null, until: Date.now() + 15000 }); live[name].delete(id); if (name === "climbs") { retireObservedTarget(id); invalidatePreStartRetries(live.climbs); } scheduleRender(); }

  function applySnapshot(name, items, complete) {
    const known = Object.fromEntries(live[name]);
    const map = new Map(Object.entries(pagination.mergeKnown(known, items, complete)));
    const now = Date.now();
    for (const [key, f] of fresh) {
      const slash = key.indexOf("/");
      if (key.slice(0, slash) !== name) continue;
      if (f.until < now) { fresh.delete(key); continue; }
      const id = key.slice(slash + 1);
      if (f.doc === null) { map.delete(id); continue; }
      const inc = map.get(id);
      if (!inc || inc.updatedAt < f.doc.updatedAt) map.set(id, f.doc);
    }
    if (name === "climbs") { for (const id of map.keys()) retireObservedTarget(id); invalidatePreStartRetries(map); }
    if (name === "tasks") {
      for (const [id, sent] of sentAnswers) {
        const d = map.get(id);
        if (!d || d.value.response || !NEEDS.includes(d.value.status)) sentAnswers.delete(id);
        else if (taskQuestion(d.value) !== sent.question) questionChanged(id, sent.question);
      }
      for (const [key, pending] of unresolvedAnswers) {
        const d = map.get(pending.taskId);
        if (!d || d.value.response || !NEEDS.includes(d.value.status)) { unresolvedAnswers.delete(key); errs.delete(key); }
        else if (taskQuestion(d.value) !== pending.question) questionChanged(pending.taskId, pending.question);
      }
    }
    const sig = [...map.values()].map((d) => d.id + ":" + d.version).join("|");
    loaded[name] = true;
    if (sig === sigs[name]) return;
    sigs[name] = sig;
    live[name] = map;
    scheduleRender();
  }

  COLLS.forEach((name, index) => {
    // Preserve connection status while the shared kit serializes and paces page walks.
    const collection = {
      list: (options) => cols[name].list(options),
      watch: (handler, options) => cols[name].watch((snap) => {
        if (conn[name] !== snap.status) { conn[name] = snap.status; renderConn(); }
        if (snap.status === "live" || (snap.status === "stale" && snap.items.length)) handler(snap);
      }, options),
    };
    pagination.watchEveryPage(collection, (items, complete) => {
      applySnapshot(name, items, complete);
      if (!loaded.__first && COLLS.every((n) => loaded[n])) { loaded.__first = true; scheduleRender(); }
    }, { intervalMs: 3000, limit: 100, walkEveryMs: 12000, walkDelayMs: index * 300 });
  });

  let trackWatches = [];
  function watchTracked() {
    trackWatches.forEach((watch) => watch.dispose());
    trackWatches = [];
    for (let i = 0; i < tracked.length; i += 20) {
      trackWatches.push(client.agent.watch((s) => mergeActions(s.items), { actionIds: tracked.slice(i, i + 20), intervalMs: 2500 }));
    }
  }
  function stableParams(value) {
    if (Array.isArray(value)) return value.map(stableParams);
    if (!value || typeof value !== "object") return value;
    return Object.fromEntries(Object.keys(value).sort().map((key) => [key, stableParams(value[key])]));
  }
  function reconcileUnresolved(items) {
    let changed = false;
    for (const [key, request] of unresolvedRequests) {
      const current = theClimb();
      if (!current || current.id !== request.binding.targetId || (current.createdAt || null) !== request.binding.createdAt) continue;
      const match = (items || []).some((item) => {
        const at = Date.parse(item.requestedAt || item.requested_at || "");
        const itemParams = item.params || {};
        // New requests have a unique ID; legacy requests require a post-send timestamp.
        const sameId = request.requestId ? itemParams.request_id === request.requestId : !itemParams.request_id && isFinite(at) && at >= request.startedAt;
        return ["done", "failed", "cancelled", "finished_unreported", "interrupted"].includes(item.status)
          && item.action === request.name && sameId && !request.seen.has(item.id)
          && JSON.stringify(stableParams(itemParams)) === request.params;
      });
      if (!match) continue;
      unresolved.delete(key); unresolvedTargets.delete(key); unresolvedRequests.delete(key);
      errs.set(key, { message: "The earlier request finished. Review the current plan before continuing." });
      changed = true;
    }
    return changed;
  }
  function mergeActions(items) {
    let changed = false, finished = false;
    for (const it of items || []) {
      const prev = actions.get(it.id);
      // A slower watch can return an older open state after another saw completion.
      if (prev && !OPEN.includes(prev.status) && OPEN.includes(it.status)) continue;
      if (!prev || prev.status !== it.status || prev.summary !== it.summary) changed = true;
      actions.set(it.id, it);
      const index = tracked.indexOf(it.id);
      if (index !== -1 && !OPEN.includes(it.status)) { tracked.splice(index, 1); finished = true; }
    }
    // Retain recent terminal states for status messages, but never discard an open action.
    const terminal = [...actions.values()].filter((action) => !OPEN.includes(action.status));
    for (const old of terminal.slice(0, Math.max(0, terminal.length - 30))) {
      actions.delete(old.id);
      const index = recent.indexOf(old.id);
      if (index !== -1) recent.splice(index, 1);
    }
    if (finished) watchTracked();
    if (reconcileUnresolved(items)) changed = true;
    if (changed) scheduleRender();
  }
  try { client.agent.watch((s) => mergeActions(s.items), { intervalMs: 4000 }); } catch (_) {}
  function track(id) {
    if (!tracked.includes(id)) tracked.push(id);
    const index = recent.indexOf(id);
    if (index !== -1) recent.splice(index, 1);
    recent.push(id);
    watchTracked();
  }
  function openAction(name) {
    if (ui.demo) return null;
    for (const a of actions.values()) if (a.action === name && OPEN.includes(a.status)) return a;
    return null;
  }
  function lastTracked(...names) {
    if (ui.demo) return null;
    for (let i = recent.length - 1; i >= 0; i--) {
      const a = actions.get(recent[i]);
      if (a && names.includes(a.action)) return a;
    }
    return null;
  }

  function preStartBinding(key, c) {
    return { targetId: c ? c.id : null, createdAt: c ? c.createdAt || null : null, revision: key === "eval" ? null : c && c.value.plan ? c.value.plan.revision ?? null : null };
  }
  function samePreStartBinding(key, binding, c) {
    const current = preStartBinding(key, c);
    return !!binding && !!c && binding.targetId === current.targetId && binding.createdAt === current.createdAt && binding.revision === current.revision;
  }
  function invalidatePreStartRetries(climbs) {
    const current = newestClimb(climbs);
    for (const key of ["eval", "rev", "go"]) {
      const error = errs.get(key);
      if (!error || !error.binding || samePreStartBinding(key, error.binding, current)) continue;
      if (unresolved.has(key)) errs.set(key, { message: "An earlier request belonged to a different target or plan; check its status.", binding: error.binding });
      else errs.delete(key);
    }
  }
  function preStartRetryBlock(key, binding) {
    const c = theClimb();
    const original = binding || (errs.get(key) && errs.get(key).binding);
    if (original && !samePreStartBinding(key, original, c)) return "This request belongs to a different target or plan.";
    if (c && unresolvedTargets.has(key) && unresolvedTargets.get(key) !== c.id) return "This request belongs to a different target.";
    const allowed = key === "eval" ? ["new", "not_feasible"] : ["planned"];
    const evaluationRecovery = key === "eval" && unresolved.has(key) && c && c.value.stage === "planned";
    if (!c || (!allowed.includes(c.value.stage) && !evaluationRecovery)) return "The climb has moved past this step.";
    const names = { eval: "evaluate_climb", rev: "revise_plan", go: "start_climb" };
    if (["eval", "rev", "go"].some((other) => other !== key && busy.has(other))) return "Another pre-start request is still being sent.";
    if ([...actions.values()].some((a) => OPEN.includes(a.status) && Object.values(names).includes(a.action) && !(unresolved.has(key) && a.action === names[key]))) return "Another pre-start action is still running.";
    return "";
  }
  async function act(key, name, params, idem, onAccepted, retrying, question, originalBinding) {
    const preStart = ["eval", "rev", "go"].includes(key);
    const answer = name === "respond_to_task";
    const pending = preStart ? unresolved : answer ? unresolvedAnswers : null;
    const lock = answer ? answerLock(key, question) : key;
    if (ui.demo || ui.preview || busy.has(lock) || (preStart && busy.has("reset"))) return null;
    if (preStart && unresolved.size && !(retrying && unresolved.has(key))) return null;
    if (answer) {
      const doc = live.tasks.get(params.task_id);
      if (!doc || taskQuestion(doc.value) !== question) { questionChanged(params.task_id, question); return null; }
      const prior = unresolvedAnswers.get(key);
      if (prior && prior.question === question && !retrying) return null;
    }
    if (preStart && retrying && preStartRetryBlock(key, originalBinding)) { scheduleRender(); return null; }
    if (preStart && originalBinding && !samePreStartBinding(key, originalBinding, theClimb())) {
      errs.set(key, { message: "The target or plan changed. Review it before continuing." });
      scheduleRender(); return null;
    }
    const binding = preStart ? originalBinding || preStartBinding(key, theClimb()) : null;
    const targetId = binding && binding.targetId;
    if (preStart && !retrying) params = Object.assign({}, params, { request_id: randomId("request") });
    const textField = ACTION_TEXT_FIELDS[name];
    const charsOver = textField && typeof params[textField[0]] === "string" ? Array.from(params[textField[0]]).length - textField[1] : 0;
    const bytesOver = jsonBytes(params) - ACTION_PARAMS_BUDGET;
    if (charsOver > 0 || bytesOver > 0) {
      const count = charsOver > 0 ? charsOver : bytesOver;
      const unit = charsOver > 0 ? "character" : "byte";
      errs.set(key, { question, binding, message: "This is too long to send (" + count + " " + unit + (count === 1 ? "" : "s") + " over). Shorten it and try again." });
      scheduleRender(); return null;
    }
    const attempt = preStart ? unresolvedRequests.get(key) || { name, params: JSON.stringify(stableParams(params)), requestId: params.request_id || null, startedAt: Date.now(), seen: new Set(actions.keys()), binding } : null;
    busy.add(lock); errs.delete(key); scheduleRender();
    let receipt;
    try {
      receipt = await client.agent.request(name, params, idem ? { idempotencyKey: idem } : undefined);
      actions.set(receipt.actionId, { id: receipt.actionId, status: "pending", action: name, params, summary: null, sessionIds: [] });
      track(receipt.actionId);
      if (pending && (!answer || pending.get(key)?.question === question)) pending.delete(key);
      if (preStart) { unresolvedTargets.delete(key); unresolvedRequests.delete(key); }
    } catch (error) {
      const current = answer && live.tasks.get(params.task_id);
      if (answer && (!current || taskQuestion(current.value) !== question)) { questionChanged(params.task_id, question); return null; }
      // These failures reject before accepting this request; transport and unknown failures may not.
      const definite = definitelyRejected(error);
      const prior = pending && pending.get(key);
      const same = prior && (!answer || prior.question === question);
      const uncertain = pending && (same || !definite);
      const operationId = same ? (answer ? prior.operationId : prior) : (error && error.operationId) || idem;
      if (uncertain) {
        pending.set(key, answer ? { taskId: params.task_id, question, operationId: operationId || null } : operationId || null);
        if (preStart && !unresolvedTargets.has(key)) unresolvedTargets.set(key, targetId);
        if (preStart && !unresolvedRequests.has(key)) unresolvedRequests.set(key, attempt);
      }
      const next = preStart ? "discarding the target" : "answering this task again";
      const message = uncertain ? "The request may have been accepted. " + (operationId ? "Retry to check its outcome before " + next + "." : "Its outcome cannot be verified here; check action progress before leaving.") : isGate(error) ? msg(error) : "Could not send the request: " + msg(error);
      errs.set(key, { question, binding, gate: isGate(error), message, retry: !uncertain || operationId ? () => act(key, name, params, operationId, onAccepted, true, question, binding) : null });
      if (preStart) {
        invalidatePreStartRetries(live.climbs);
        if (reconcileUnresolved([...actions.values()])) scheduleRender();
      }
      return null;
    } finally { busy.delete(lock); scheduleRender(); }
    if (onAccepted && (!preStart || samePreStartBinding(key, binding, theClimb()))) await onAccepted();
    return receipt;
  }
  async function run(key, fn, prefix, lock, question) {
    lock = lock || key;
    if (ui.demo || ui.preview || busy.has(lock)) return false;
    busy.add(lock); errs.delete(key); scheduleRender();
    try { await fn(); return true; }
    catch (error) {
      if (question && key.startsWith("resp:")) {
        const id = key.slice(5), current = live.tasks.get(id);
        if (current && taskQuestion(current.value) !== question) { questionChanged(id, question); return false; }
      }
      errs.set(key, { question, message: (prefix || "") + msg(error), retry: error && error.code === "QUESTION_CHANGED" ? null : () => run(key, fn, prefix, lock, question) });
      return false;
    }
    finally { busy.delete(lock); scheduleRender(); }
  }
  function retireObservedTarget(id) {
    for (const key of Object.keys(pendingCreates)) {
      const pending = pendingCreates[key];
      if ((key === "own" || key.startsWith("pick:")) && pending.id === id) {
        pending.observed = true;
        delete pendingCreates[key];
        errs.delete(key);
      }
    }
  }
  // A retry must reuse the exact request if the earlier create might have landed.
  async function createPending(name, key) {
    const pending = pendingCreates[key];
    try {
      const options = { idempotencyKey: pending.id };
      if (name === "climbs") options.id = pending.id;
      const doc = await cols[name].create(pending.value, options);
      if (pending.observed) return null;
      if (pendingCreates[key] === pending) delete pendingCreates[key];
      return doc;
    } catch (error) {
      if (pending.observed) return null;
      if (!pending.uncertain && definitelyRejected(error) && pendingCreates[key] === pending) delete pendingCreates[key];
      else {
        pending.uncertain = true;
        throw new Error("The earlier create may have succeeded. Retry to check the earlier request first. " + msg(error));
      }
      throw error;
    }
  }
  function targetCreatePending() { return Object.keys(pendingCreates).some((key) => key === "own" || key.startsWith("pick:")); }
  function suggestionRecoveryBusy() { return busy.has("reset") || [...busy].some((key) => key.startsWith("offer:")); }
  async function mutate(name, id, change) {
    for (let i = 0; i < 4; i++) {
      const cur = await cols[name].get(id);
      if (!cur) throw new Error("It was deleted meanwhile.");
      const value = change(JSON.parse(JSON.stringify(cur.value)), cur);
      if (value === null) return cur; // nothing to change
      try {
        const doc = await cols[name].replace(id, value, { ifVersion: cur.version });
        setLocal(name, doc);
        return doc;
      } catch (error) {
        if (error.code === "CONFLICT" || (error.code === "UNAVAILABLE" && error.retryable)) continue;
        throw error;
      }
    }
    throw new Error("It kept changing under us. Try again.");
  }
  const nowIso = () => new Date().toISOString();
  const viewerName = () => (client.context.viewer && client.context.viewer.displayName) || undefined;

  // ---------- reusable bits ----------
  function field(id, attrs) {
    const tag = attrs && attrs.multiline ? "textarea" : "input";
    const draftKey = (attrs && attrs.draftKey) || id;
    const a = Object.assign({}, attrs, { id, value: drafts[draftKey] || "" });
    delete a.multiline; delete a.draftKey;
    const onEnter = a.onEnter; delete a.onEnter;
    const node = h(tag, a);
    node.addEventListener("input", () => { drafts[draftKey] = node.value; });
    if (onEnter) node.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (tag === "input" || e.metaKey || e.ctrlKey)) { e.preventDefault(); onEnter(); }
    });
    return node;
  }
  function errLine(key) {
    const e = errs.get(key);
    if (!e) return null;
    const blocked = e.retry && ["eval", "rev", "go"].includes(key) ? preStartRetryBlock(key) : "";
    return h("p", { class: "error", role: "alert" }, e.message + " ",
      e.retry ? h("button", { type: "button", class: "link", disabled: !!blocked, onclick: () => e.retry() }, "Retry") : null,
      blocked ? " " + blocked : null);
  }
  function badge(text, tone) {
    return h("span", { class: "badge " + (tone || "") }, h("span", { class: "dot" }), text);
  }
  const STAGE = {
    new: ["Target picked", "accent"], evaluating: ["Evaluating", "accent"],
    planned: ["Plan ready", "warn"], not_feasible: ["Not climbable", "crit"], climbing: ["Climbing", "good"],
    paused: ["Paused", "serious"], done: ["Done", ""],
  };
  const stageBadge = (stage) => badge((STAGE[stage] || [stage])[0], (STAGE[stage] || [])[1]);
  const TASK = {
    todo: ["To do", ""], running: ["Running", "accent"], needs_approval: ["Needs approval", "warn"],
    needs_input: ["Needs input", "warn"], blocked: ["Blocked", "serious"], done: ["Done", "good"],
    failed: ["Failed", "crit"], skipped: ["Skipped", ""],
  };
  const HYP = {
    proposed: ["Proposed", ""], queued: ["Queued", ""], testing: ["Testing", "accent"], won: ["Won", "good"],
    lost: ["Lost", "crit"], inconclusive: ["Inconclusive", "serious"], dropped: ["Dropped", ""],
  };
  const refAttrs = (coll, doc, label) => (ui.demo ? {} : { "data-omnigent-ref": coll + "/" + doc.id, "data-omnigent-label": label });
  function openSessionBtn(sessionId, label) {
    if (!sessionId || ui.demo) return null;
    return h("button", { type: "button", class: "small", onclick: () => client.navigation.openSession(sessionId, { display: "tab" }).catch(() => {}) }, label || "Open session");
  }
  function confirmInline(prompt, yesLabel, onYes, disabled) {
    return h("span", { class: "confirm" }, prompt,
      h("button", { type: "button", class: "small danger", disabled, onclick: () => { ui.confirm = null; onYes(); } }, yesLabel),
      h("button", { type: "button", class: "small", onclick: () => { ui.confirm = null; scheduleRender(); } }, "Cancel"));
  }
  function actionStatus(a, labels) {
    if (!a) return null;
    if (OPEN.includes(a.status)) {
      return h("div", { class: "row sub", role: "status" }, h("span", { class: "spinner" }),
        (labels && labels.open) || "Working…", h("span", { class: "muted small-text" }, "(" + a.status.replace("_", " ") + ")"),
        openSessionBtn(a.sessionId || (a.sessionIds || [])[0], "Watch session"));
    }
    const ok = a.status === "done";
    return h("div", { class: "stack" },
      h("div", { class: "row small-text " + (ok ? "sub" : "error") }, ok ? "✓ Finished" : "Ended: " + a.status.replace(/_/g, " ")),
      a.summary ? md(a.summary, "small-text") : null);
  }
  function detailsBox(id, title, body, cls) {
    const d = h("details", { class: cls === undefined ? "card" : cls }, h("summary", {}, title), body);
    if (ui.open[id]) d.open = true;
    d.addEventListener("toggle", () => { ui.open[id] = d.open; });
    return d;
  }

  // ---------- derived ----------
  function newestClimb(climbs) {
    let pick = null;
    for (const c of climbs.values()) if (!pick || (c.createdAt || "") > (pick.createdAt || "")) pick = c;
    return pick;
  }
  function theClimb() { return newestClimb(store.climbs); }
  const mine = (coll, c) => [...store[coll].values()].filter((d) => c && d.value.climb_id === c.id);
  const primaryOf = (c) => { const all = mine("series", c); return all.find((s) => s.value.role === "primary") || all[0] || null; };
  function taskQuestion(value) {
    return JSON.stringify([value.status, value.title || "", value.kind || "", value.ask || "", value.detail || "", value.options || [], value.asked_at || ""]);
  }
  function questionDigest(value) {
    const input = unescape(encodeURIComponent(value));
    const length = Math.ceil((input.length + 9) / 64) * 64;
    const bytes = new Uint8Array(length);
    for (let i = 0; i < input.length; i++) bytes[i] = input.charCodeAt(i);
    bytes[input.length] = 128;
    const bits = input.length * 8;
    for (let i = 0; i < 8; i++) bytes[length - 1 - i] = Math.floor(bits / Math.pow(256, i)) & 255;
    const k = [
      0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
      0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
      0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
      0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
      0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
      0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
      0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
      0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2,
    ];
    const state = [0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];
    const rotr = (x, n) => (x >>> n) | (x << (32 - n));
    for (let offset = 0; offset < length; offset += 64) {
      const words = new Uint32Array(64);
      for (let i = 0; i < 16; i++) { const at = offset + i * 4; words[i] = ((bytes[at] << 24) | (bytes[at + 1] << 16) | (bytes[at + 2] << 8) | bytes[at + 3]) >>> 0; }
      for (let i = 16; i < 64; i++) {
        const x = words[i - 15], y = words[i - 2];
        words[i] = (words[i - 16] + (rotr(x, 7) ^ rotr(x, 18) ^ (x >>> 3)) + words[i - 7] + (rotr(y, 17) ^ rotr(y, 19) ^ (y >>> 10))) >>> 0;
      }
      let [a,b,c,d,e,f,g,h] = state;
      for (let i = 0; i < 64; i++) {
        const t1 = (h + (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) + ((e & f) ^ (~e & g)) + k[i] + words[i]) >>> 0;
        const t2 = ((rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) >>> 0;
        h = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0;
      }
      const next = [a,b,c,d,e,f,g,h];
      for (let i = 0; i < 8; i++) state[i] = (state[i] + next[i]) >>> 0;
    }
    return state.map((part) => part.toString(16).padStart(8, "0")).join("");
  }
  function answerLock(key, question) { return key + ":" + question; }
  function answerOf(t) { const sent = sentAnswers.get(t.id); return sent && sent.question === taskQuestion(t.value) ? sent.response : null; }
  function questionChanged(id, question, doc) {
    const sent = sentAnswers.get(id);
    if (sent && sent.question === question) sentAnswers.delete(id);
    const actionKey = "resp:" + id + ":a";
    const pending = unresolvedAnswers.get(actionKey);
    if (pending && pending.question === question) unresolvedAnswers.delete(actionKey);
    for (const key of ["resp:" + id, actionKey]) {
      const error = errs.get(key);
      if (error && error.question === question) errs.delete(key);
    }
    const key = "resp:" + id;
    if (!errs.has(key)) errs.set(key, { message: "The question changed. Review it before answering." });
    if (doc) setLocal("tasks", doc); else scheduleRender();
  }
  const waiting = (t) => NEEDS.includes(t.value.status) && !t.value.response && !answerOf(t);
  const waitingTasks = (c) => mine("tasks", c).filter(waiting).sort((a, b) => NEEDS.indexOf(a.value.status) - NEEDS.indexOf(b.value.status));
  function workingAction() {
    const e = openAction("evaluate_climb"); if (e) return [e, "Checking the metric and where it can be measured, then drafting a plan…"];
    const r = openAction("revise_plan"); if (r) return [r, "Revising the plan with your feedback…"];
    const s = openAction("start_climb"); if (s) return [s, "Setting up the climb…"];
    return null;
  }
  const planWaiting = (c) => !!c && c.value.stage === "planned" && !workingAction() && !busy.has("go") && !busy.has("rev") && unresolved.size === 0;
  function stats(c) {
    const s = primaryOf(c);
    const metric = (c && c.value.metric) || {};
    const v = s ? s.value : {};
    const dir = v.direction || metric.direction || "lower";
    const unit = v.unit !== undefined ? v.unit : metric.unit;
    const pts = (v.points || []).filter((p) => isNum(p.value));
    let best = null;
    for (const p of pts) if (best === null || better(dir, p.value, best)) best = p.value;
    const baseline = isNum(v.baseline) ? v.baseline : isNum(metric.baseline) ? metric.baseline : pts.length ? pts[0].value : null;
    const target = isNum(v.target) ? v.target : isNum(metric.target) ? metric.target : null;
    const latest = pts.length ? pts[pts.length - 1].value : null;
    let progress = null;
    if (isNum(best) && isNum(baseline) && isNum(target) && target !== baseline) progress = Math.max(0, Math.min(1, (best - baseline) / (target - baseline)));
    return { series: s, dir, unit, pts, best, baseline, target, latest, progress, gain: gainPct(dir, baseline, best), name: v.name || metric.name || "Metric" };
  }
  function seriesStats(s) {
    const v = s.value, dir = v.direction || "lower";
    const pts = (v.points || []).filter((p) => isNum(p.value));
    let best = null;
    for (const p of pts) if (best === null || better(dir, p.value, best)) best = p.value;
    const baseline = isNum(v.baseline) ? v.baseline : pts.length ? pts[0].value : null;
    return { series: s, dir, unit: v.unit, pts, best, baseline, target: isNum(v.target) ? v.target : null, latest: pts.length ? pts[pts.length - 1].value : null, gain: gainPct(dir, baseline, best), name: v.name, guardrail: true };
  }

  // ---------- chrome ----------
  function renderConn() {
    const states = COLLS.map((n) => conn[n]);
    const status = document.getElementById("conn");
    if (!status) return;
    status.textContent = states.includes("reconnecting") ? "Reconnecting…" : states.includes("stale") ? "Offline, showing last data" : states.includes("loading") ? "Loading…" : "";
  }
  function renderTop() {
    const c = theClimb();
    document.getElementById("crumb").textContent = c ? c.value.title : "";
    const n = c ? waitingTasks(c).length : 0;
    const plan = planWaiting(c);
    const node = document.getElementById("needs-top");
    if (!n && !plan) { node.replaceChildren(); return; }
    const text = plan && !n ? "⚑ Plan waiting for your go" : "⚑ " + (n + (plan ? 1 : 0)) + " waiting on you";
    node.replaceChildren(h("button", { type: "button", class: "needs-pill", title: "Show what's waiting for your approval or input",
      onclick: () => { const t = document.querySelector(".attn-target"); if (t && t.scrollIntoView) t.scrollIntoView({ behavior: "smooth", block: "start" }); } }, text));
  }
  const scrollPage = (top) => { if (typeof window.scrollTo === "function") window.scrollTo(0, top); };
  function setDemo(on) { ui.demo = on; store = on ? demo : live; ui.confirm = null; scheduleRender(); scrollPage(0); }
  const demoBanner = () => h("div", { class: "notice demo", role: "note" }, h("span", {}, h("strong", {}, "Example climb. "), "Made-up data showing what a running climb looks like. Buttons are off here."),
    h("button", { type: "button", class: "small", onclick: () => setDemo(false) }, "← Back to picking a target"));

  function render() {
    const active = document.activeElement;
    const focus = active && active.id ? { id: active.id, s: active.selectionStart, e: active.selectionEnd } : null;
    const main = document.getElementById("main");
    if (!main) return;
    const scrollY = window.scrollY || 0;
    let content;
    if (!ui.demo && !loaded.__first) content = [h("p", { class: "muted" }, h("span", { class: "spinner" }), " Loading…")];
    else {
      const c = theClimb();
      content = [ui.demo ? demoBanner() : null, c ? renderClimb(c) : renderPick()];
    }
    main.replaceChildren();
    append(main, content);
    renderTop(); renderConn();
    drawCharts();
    scrollPage(scrollY);
    if (focus) {
      const f = document.getElementById(focus.id);
      if (f) { f.focus(); try { if (focus.s !== null && focus.s !== undefined) f.setSelectionRange(focus.s, focus.e); } catch (_) {} }
    }
  }
  function stepper(stage) {
    const map = { new: 1, evaluating: 1, not_feasible: 1, planned: 2, climbing: 3, paused: 3, done: 3 };
    const idx = stage ? (map[stage] === undefined ? 1 : map[stage]) : 0;
    const names = ["Target", "Feasibility", "Plan", "Climb"];
    return h("div", { class: "stepper", role: "list" }, names.map((n, i) => {
      let cls = "step", mark = "";
      if (i < idx || (stage === "done" && i === 3)) { cls += " done"; mark = " ✓"; }
      else if (i === idx) { if (stage === "not_feasible") { cls += " failed"; mark = " ✕"; } else cls += " current"; }
      return h("div", { class: cls, role: "listitem", "aria-current": i === idx ? "step" : null }, (i + 1) + " · " + n + mark);
    }));
  }

  // ---------- step 1: pick the target ----------
  function renderPick() {
    return [
      h("div", {},
        h("h2", {}, "What should get better?"),
        h("p", { class: "sub" }, "This Hill climber works on one target. Pick it here; the agent checks that it can be climbed, plans the climb with you and runs it once you say go. For another target later, create another Hill climber from the template.")),
      stepper(null),
      h("section", { class: "grid2" }, scanCard(), ownCard()),
      errLine("reset"), suggestionsSection(),
      h("p", { class: "muted small-text", style: "margin-top:20px" }, "Not sure what a climb looks like? ",
        h("button", { type: "button", class: "link small-text", onclick: () => setDemo(true) }, "See an example climb")),
    ];
  }
  function scanCard() {
    const open = openAction("scan_sessions");
    const last = lastTracked("scan_sessions");
    const hint = () => (drafts["scan-hint"] || "").trim();
    const go = () => act("scan", "scan_sessions", hint() ? { hint: hint() } : {});
    return h("div", { class: "card stack" },
      h("h3", {}, "Suggest from my recent sessions"),
      h("p", { class: "sub small-text" }, "The agent reads your recent sessions and proposes targets that have a number attached: latency, test or build time, flakiness, error rates, cost, eval scores."),
      h("p", { class: "muted small-text" }, "People with access to this space can see the suggestions and the session details they cite."),
      field("scan-hint", { placeholder: "Optional focus, e.g. “CI time for webapp tests”", maxlength: 500, "data-omnigent-requires": "action", onEnter: go }),
      h("div", { class: "row" }, h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: !!open || busy.has("scan"), onclick: go },
        open ? "Scanning…" : busy.has("scan") ? "Requesting…" : store.suggestions.size ? "Scan again" : "Scan recent sessions")),
      errLine("scan"),
      actionStatus(open || last, { open: "Reading your recent sessions…" }));
  }
  function ownCard() {
    return h("div", { class: "card stack" },
      h("h3", {}, "…or name the target yourself"),
      h("p", { class: "sub small-text" }, "Say what should get better. The agent checks whether it can be climbed and drafts a plan."),
      field("own-title", { placeholder: "e.g. p95 latency of the search API", maxlength: 200, "data-omnigent-requires": "write", onEnter: () => pick(null) }),
      field("own-desc", { multiline: true, rows: 3, maxlength: 4000, placeholder: "Context (optional): where it's measured, why it matters, constraints, dashboards or commands you already use", "data-omnigent-requires": "write" }),
      h("div", { class: "row" }, h("button", { type: "button", class: "primary", "data-omnigent-requires": "write", disabled: busy.has("own") || [...busy].some((k) => k.startsWith("pick:")) || targetCreatePending() || suggestionRecoveryBusy(), onclick: () => pick(null) }, busy.has("own") ? "Starting…" : "Climb this target")),
      errLine("own"));
  }
  function pick(sugg) {
    if (targetCreatePending() || suggestionRecoveryBusy()) return;
    const key = sugg ? "pick:" + sugg.id : "own";
    return run(key, async () => {
      let value = pendingCreates[key] && pendingCreates[key].value;
      if (!value && sugg) {
        const s = sugg.value;
        value = { title: s.title.slice(0, 200), stage: "new", source: "suggested", updated_at: nowIso() };
        if (s.description) value.description = s.description;
        if ((s.evidence || []).length) value.evidence = s.evidence.slice(0, 20);
        if (s.metric && s.metric.name) value.metric = Object.assign({}, s.metric);
      } else if (!value) {
        const title = (drafts["own-title"] || "").trim();
        if (!title) throw new Error("Name the target first.");
        value = { title, stage: "new", source: "user", updated_at: nowIso() };
        const desc = (drafts["own-desc"] || "").trim();
        if (desc) value.description = desc;
      }
      if (!pendingCreates[key]) pendingCreates[key] = { value: JSON.parse(JSON.stringify(value)), id: randomId("pick") };
      value = pendingCreates[key].value;
      const doc = await createPending("climbs", key);
      if (!doc) return;
      setLocal("climbs", doc);
      if (!sugg) {
        if ((drafts["own-title"] || "").trim() === value.title) drafts["own-title"] = "";
        if ((drafts["own-desc"] || "").trim() === (value.description || "")) drafts["own-desc"] = "";
      }
      // Request right away: the host accepts an action only shortly after the click.
      if (canAct() && !(await act("eval", "evaluate_climb", { climb_id: doc.id }, undefined, undefined, false, undefined, preStartBinding("eval", doc)))) {
        const e = errs.get("eval");
        if (e && e.gate) errs.set("eval", { message: "Click “Evaluate feasibility” to start." });
      }
      if (sugg) { try { await mutate("suggestions", sugg.id, (v) => { v.status = "picked"; v.updated_at = nowIso(); return v; }); } catch (_) { /* cosmetic */ } }
    });
  }
  function suggestionsSection() {
    const all = [...store.suggestions.values()];
    const open = all.filter((s) => ["open", "saved"].includes(s.value.status || "open")).sort(byCreated);
    const tried = all.filter((s) => s.value.status === "not_feasible").sort(byCreated);
    const picked = all.filter((s) => s.value.status === "picked").sort(byCreated);
    const dismissed = all.filter((s) => s.value.status === "dismissed").length;
    if (!open.length && !tried.length && !picked.length) return dismissed ? h("p", { class: "muted small-text", style: "margin-top:14px" }, dismissed + " dismissed suggestion" + (dismissed === 1 ? "" : "s") + ". Scan again for more.") : null;
    return [
      h("div", { class: "group-title" }, "Suggestions · " + (open.length + tried.length + picked.length)),
      h("div", { class: "sugg-list" }, open.concat(tried, picked).map(suggestionCard)),
    ];
  }
  async function hasClimb() {
    let cursor = null;
    const seen = new Set();
    for (let pages = 0; pages < 10; pages++) {
      const page = await cols.climbs.list(cursor ? { limit: 1, cursor } : { limit: 1 });
      if ((page.items || []).length) return true;
      if (!page.nextCursor) return false;
      if (seen.has(page.nextCursor)) throw new Error("Could not verify whether a target exists. Try again.");
      seen.add(page.nextCursor); cursor = page.nextCursor;
    }
    throw new Error("Could not verify whether a target exists. Try again.");
  }
  function suggestionCard(s) {
    const v = s.value, key = "pick:" + s.id, dkey = "dis:" + s.id;
    const picking = busy.has("own") || [...busy].some((k) => k.startsWith("pick:")) || targetCreatePending() || suggestionRecoveryBusy();
    const m = v.metric || {};
    const tried = v.status === "not_feasible", picked = v.status === "picked";
    const offerKey = "offer:" + s.id;
    const offerAgain = () => {
      if (targetCreatePending() || suggestionRecoveryBusy() || busy.has("own") || [...busy].some((key) => key.startsWith("pick:"))) return;
      return run(offerKey, async () => {
        if (await hasClimb()) throw new Error("A target already exists; reopen it before changing this suggestion.");
        if (targetCreatePending() || busy.has("own") || [...busy].some((key) => key.startsWith("pick:"))) throw new Error("Wait for the target request to finish first.");
        await mutate("suggestions", s.id, (x) => { if (x.status !== "picked") return null; x.status = "saved"; x.updated_at = nowIso(); return x; });
      });
    };
    return h("div", Object.assign({ class: "card sugg" + (tried ? " tried" : "") }, refAttrs("suggestions", s, v.title)),
      h("div", { class: "row" }, tried ? badge("Not climbable last time", "crit") : picked ? badge("Previously picked", "warn") : v.status === "saved" ? badge("Saved", "accent") : badge("Suggested", "accent")),
      h("div", { class: "t" }, v.title),
      v.description ? inlineMd(v.description) : null,
      m.name ? h("div", { class: "small-text sub" }, "Metric: " + m.name + (m.unit ? " (" + m.unit + ")" : "") + (m.direction ? ", " + m.direction + " is better" : "")) : null,
      (v.evidence || []).slice(0, 3).map((e) => h("div", { class: "row small-text muted", style: "flex-wrap:nowrap" },
        h("span", {}, "↳ " + e.title + (e.note ? ": " + e.note : "")), openSessionBtn(e.session_id, "Open"))),
      h("div", { class: "row actions" },
        picked ? h("button", { type: "button", "data-omnigent-requires": "write", disabled: picking || busy.has("reset") || busy.has(offerKey), onclick: offerAgain }, busy.has(offerKey) ? "Restoring…" : "Offer again") : h("button", { type: "button", class: tried ? "" : "primary", "data-omnigent-requires": "write", disabled: picking || busy.has(dkey), onclick: () => pick(s) }, busy.has(key) ? "Starting…" : tried ? "Try again" : "Climb this"),
        picked ? null : h("button", { type: "button", "data-omnigent-requires": "write", disabled: picking || busy.has(dkey), onclick: () => run(dkey, () => mutate("suggestions", s.id, (x) => { x.status = "dismissed"; x.updated_at = nowIso(); return x; })) }, busy.has(dkey) ? "Dismissing…" : "Dismiss")),
      errLine(key), errLine(dkey), errLine(offerKey));
  }
  function otherSuggestions() {
    if (ui.demo) return null;
    const rest = [...store.suggestions.values()].filter((s) => ["open", "saved"].includes(s.value.status || "open")).sort(byCreated);
    if (!rest.length) return null;
    return h("div", { style: "margin-top:14px" }, detailsBox("others", "Other suggestions from the scan (" + rest.length + ")", [
      h("p", { class: "sub small-text" }, "This Hill climber works on one target. To climb one of these, create another Hill climber from the template and enter it there as your own target."),
      rest.map((s) => h("div", Object.assign({ class: "item" }, refAttrs("suggestions", s, s.value.title)),
        h("div", { class: "t" }, s.value.title), s.value.description ? inlineMd(s.value.description, "sub small-text") : null)),
    ]));
  }

  // ---------- the climb ----------
  function renderClimb(c) {
    const v = c.value;
    const climbing = ["climbing", "paused", "done"].includes(v.stage);
    return [
      h("div", refAttrs("climbs", c, v.title),
        h("div", { class: "row" }, stageBadge(v.stage),
          h("span", { class: "muted small-text" }, v.source === "suggested" ? "Suggested from your sessions" : "Your target"),
          v.updated_at ? h("span", { class: "muted small-text" }, "· updated " + rel(v.updated_at)) : null),
        h("h2", { style: "margin-top:6px" }, v.title),
        v.description ? md(v.description, "sub") : null),
      stepper(v.stage),
      climbing ? renderClimbing(c) : renderPre(c),
      otherSuggestions(),
    ];
  }
  function evidenceCard(v) {
    if (!(v.evidence || []).length) return null;
    return h("div", { class: "card" }, h("h3", {}, "Why this came up"),
      v.evidence.map((e) => h("div", { class: "item" },
        h("div", { class: "row" }, h("span", { class: "t" }, e.title), openSessionBtn(e.session_id)),
        e.note ? h("div", { class: "sub small-text" }, e.note) : null)));
  }
  function feasibilityCard(v, collapsed) {
    const f = v.feasibility;
    if (!f) return null;
    const verdict = { feasible: ["good", "✓", "Climbable"], caveats: ["warn", "!", "Climbable, with caveats"], not_feasible: ["crit", "✕", "Not climbable right now"] }[f.verdict] || ["warn", "?", "Undecided"];
    const iconFor = (s) => h("span", { class: "icon " + s, "aria-hidden": "true" }, s === "pass" ? "✓" : s === "warn" ? "!" : "✕");
    const cm = { yes: "pass", partial: "warn", no: "fail" }[f.clear_metric];
    const env = { local: "pass", staging: "pass", prod_only: "warn", none: "fail" }[f.environment];
    const body = [
      h("div", { class: "verdict " + verdict[0] }, h("span", { class: "icon " + (verdict[0] === "good" ? "pass" : verdict[0] === "warn" ? "warn" : "fail") }, verdict[1]), verdict[2]),
      h("ul", { class: "checks" },
        f.clear_metric ? h("li", {}, iconFor(cm || "warn"), h("div", {}, h("div", { class: "t" }, "Clear metric: " + ({ yes: "yes", partial: "partly", no: "no" }[f.clear_metric])), f.clear_metric_note ? h("div", { class: "sub small-text" }, f.clear_metric_note) : null)) : null,
        f.environment ? h("li", {}, iconFor(env || "warn"), h("div", {},
          h("div", { class: "t" }, "Where a change can be measured"),
          h("div", { class: "ladder" }, [["local", "Locally reproducible"], ["staging", "Dev or staging environment"], ["prod_only", "Prod only"], ["none", "Nowhere"]].map(([k, label]) => h("span", { class: f.environment === k ? "on" : "" }, (f.environment === k ? "● " : "") + label))),
          f.environment_note ? h("div", { class: "sub small-text" }, f.environment_note) : null)) : null,
        (f.checks || []).map((ck) => h("li", {}, iconFor(ck.status), h("div", {}, h("div", { class: "t" }, ck.label), ck.note ? h("div", { class: "sub small-text" }, ck.note) : null)))),
      (f.reasons || []).length ? [h("h4", {}, f.verdict === "not_feasible" ? "Why not" : "Notes"), h("ul", { class: "small-text" }, f.reasons.map((r) => h("li", {}, r)))] : null,
      (f.unblockers || []).length ? [h("h4", {}, "What would make it climbable"), h("ul", { class: "small-text" }, f.unblockers.map((r) => h("li", {}, r)))] : null,
    ];
    if (collapsed) return detailsBox("feas", "Feasibility", body);
    return h("div", { class: "card" }, h("h3", {}, "Feasibility"), body);
  }
  function metricCard(v) {
    const m = v.metric;
    if (!m || !m.name) return null;
    return h("div", { class: "card" }, h("h3", {}, "Metric"),
      h("dl", { class: "kv" },
        h("dt", {}, "Name"), h("dd", {}, m.name + (m.unit ? " (" + m.unit + ")" : "")),
        h("dt", {}, "Goal"), h("dd", {}, m.direction === "higher" ? "Higher is better" : "Lower is better"),
        isNum(m.baseline) ? [h("dt", {}, "Baseline"), h("dd", {}, fmt(m.baseline, m.unit))] : null,
        isNum(m.target) ? [h("dt", {}, "Target"), h("dd", {}, fmt(m.target, m.unit))] : null,
        m.how_measured ? [h("dt", {}, "Measured by"), h("dd", {}, md(m.how_measured))] : null));
  }
  function planBody(v) {
    const p = v.plan || {};
    return [
      p.summary ? h("p", { class: "t" }, p.summary) : null,
      p.markdown ? md(p.markdown) : null,
      (p.loop || []).length ? [h("h4", {}, "Each iteration"), h("ol", { class: "small-text" }, p.loop.map((s) => h("li", {}, s)))] : null,
      p.budget ? [h("h4", {}, "Budget and stopping rule"), h("p", { class: "small-text" }, p.budget)] : null,
      (p.risks || []).length ? [h("h4", {}, "Risks"), h("ul", { class: "small-text" }, p.risks.map((s) => h("li", {}, s)))] : null,
    ];
  }
  function conversationCard(c, afterGrid) {
    const fb = c.value.feedback || [];
    if (!fb.length) return null;
    const key = "conversation/" + c.id;
    const expanded = !!ui.open[key];
    return h("section", { class: "card", "aria-label": "Conversation", style: afterGrid ? "margin-top:14px" : "" },
      h("h3", {}, "Conversation"),
      (expanded ? fb : fb.slice(-3)).map((f) => h("div", { class: "item small-text" },
        h("span", { class: "muted" }, (f.kind === "agent" ? "Agent" : f.by || "You") + (f.at ? " · " + rel(f.at) : "") + (f.kind === "go" ? " · said go" : "") + ": "), f.text)),
      fb.length > 3 ? h("button", { type: "button", class: "small", "aria-expanded": expanded ? "true" : "false", onclick: () => { ui.open[key] = !expanded; scheduleRender(); } }, expanded ? "Show fewer" : "Show all (" + fb.length + ")") : null);
  }
  // The 30 KiB guard also holds operation metadata and reference-index updates.
  const RECORD_BUDGET = 26 * 1024;
  function jsonBytes(value) { return unescape(encodeURIComponent(JSON.stringify(value))).length; }
  function fitFeedback(value, entry) {
    value.feedback = (value.feedback || []).concat([entry]).slice(-50);
    while (value.feedback.length > 1 && jsonBytes(value) > RECORD_BUDGET) value.feedback.shift();
    if (jsonBytes(value) > RECORD_BUDGET) {
      const chars = Array.from(entry.text);
      let low = 0, high = chars.length;
      while (low < high) {
        const middle = Math.ceil((low + high) / 2);
        entry.text = chars.slice(0, middle).join("");
        if (jsonBytes(value) <= RECORD_BUDGET) low = middle; else high = middle - 1;
      }
      entry.text = chars.slice(0, low).join("");
      if (!entry.text || jsonBytes(value) > RECORD_BUDGET) throw new Error("The climb has no room for this note.");
    }
  }
  // The action already carries the full answer; fit its saved copy within the guard budget.
  function fitResponse(value) {
    if (jsonBytes(value) <= RECORD_BUDGET) return;
    const chars = Array.from(value.response.text || "");
    let low = 0, high = chars.length;
    while (low < high) {
      const middle = Math.ceil((low + high) / 2);
      value.response.text = chars.slice(0, middle).join("");
      if (jsonBytes(value) <= RECORD_BUDGET) low = middle; else high = middle - 1;
    }
    value.response.text = chars.slice(0, low).join("");
    if (jsonBytes(value) > RECORD_BUDGET) throw new Error("The task has no room to save this answer.");
  }
  // Runs after the action request went out, so a failure here retries the note only.
  async function addFeedback(c, text, kind, draftId) {
    if (!client.can("write") || !text) {
      if (draftId && (drafts[draftId] || "").trim() === text) drafts[draftId] = "";
      return true;
    }
    return run("fb", async () => {
      await mutate("climbs", c.id, (v) => {
        const last = (v.feedback || []).slice(-1)[0];
        if (last && last.kind === kind && last.text === text && Date.now() - (Date.parse(last.at || "") || 0) < 5 * 60 * 1000) return null;
        v.updated_at = nowIso();
        fitFeedback(v, Object.assign({ text, at: nowIso(), kind }, viewerName() ? { by: viewerName() } : {}));
        return v;
      });
      if (draftId && (drafts[draftId] || "").trim() === text) drafts[draftId] = "";
    }, "Sent to the agent, but saving the note failed: ");
  }
  function discardBlocked() {
    return busy.has("reset") || busy.has("eval") || busy.has("rev") || busy.has("go") || unresolved.size > 0 || !!workingAction();
  }
  function changeTargetControl(c) {
    if (ui.confirm === "reset") return confirmInline("Discard this target" + (c.value.plan ? " and its plan" : "") + "?", "Discard", () => resetTarget(c), discardBlocked());
    return h("button", { type: "button", "data-omnigent-requires": "write", disabled: discardBlocked(),
      onclick: () => { ui.confirm = "reset"; scheduleRender(); } }, busy.has("reset") ? "Discarding…" : "Pick a different target");
  }
  function resetTarget(c) {
    if (discardBlocked()) return;
    let attempted = false;
    let status = c.value.stage === "not_feasible" ? "not_feasible" : "saved";
    return run("reset", async () => {
      const cur = await cols.climbs.get(c.id);
      if (cur) {
        if (!["new", "planned", "not_feasible"].includes(cur.value.stage)) throw new Error("This climb has already started or is being evaluated; it cannot be discarded.");
        status = cur.value.stage === "not_feasible" ? "not_feasible" : "saved";
        attempted = true;
        await cols.climbs.delete(c.id, { ifVersion: cur.version });
      } else if (!attempted) throw new Error("This target was already deleted.");
      setDeleted("climbs", c.id);
      if (await hasClimb()) throw new Error("Another target exists; its suggestions were left alone.");
      for (const s of [...live.suggestions.values()]) {
        if (s.value.status !== "picked") continue;
        await mutate("suggestions", s.id, (x) => { if (x.status !== "picked") return null; x.status = status; x.updated_at = nowIso(); return x; });
      }
    });
  }
  function renderPre(c) {
    const v = c.value, out = [];
    const working = workingAction();
    const last = lastTracked("evaluate_climb", "revise_plan", "start_climb");
    if (working) out.push(h("div", { class: "card" }, actionStatus(working[0], { open: working[1] })));
    else if (v.stage === "evaluating") out.push(h("div", { class: "card row sub" }, h("span", { class: "spinner" }), "The agent is evaluating this target…"));
    else if (last && last.status !== "done") out.push(h("div", { class: "card" }, actionStatus(last)));
    out.push(errLine("eval"), errLine("rev"), errLine("go"));
    out.push(mine("tasks", c).filter((t) => !waiting(t)).map((t) => [errLine("resp:" + t.id), errLine("resp:" + t.id + ":a")]));
    const needs = waitingTasks(c);
    if (needs.length) out.push(needsPanel(needs));

    if (v.stage === "new" && !working) {
      const ctxId = "ctx-eval";
      const go = () => act("eval", "evaluate_climb", (drafts[ctxId] || "").trim() ? { climb_id: c.id, context: drafts[ctxId].trim() } : { climb_id: c.id }, undefined, undefined, false, undefined, preStartBinding("eval", c));
      out.push(h("div", { class: "card stack attn-soft" },
        h("h3", {}, "Next: check whether this can be climbed"),
        h("p", { class: "sub small-text" }, "The agent checks for a clear metric with a direction, then where a change can be measured: locally, in a dev or staging environment, or only in prod. Then it drafts a plan, or explains why it can't."),
        field(ctxId, { multiline: true, rows: 2, placeholder: "Anything it should know? Dashboards, commands, constraints (optional)", "data-omnigent-requires": "action" }),
        h("div", { class: "row" },
          h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: busy.has("eval") || busy.has("reset") || unresolved.size > 0, onclick: go }, busy.has("eval") ? "Requesting…" : "Evaluate feasibility"),
          changeTargetControl(c)),
        errLine("reset")));
    }
    out.push(evidenceCard(v));

    if (v.stage === "planned") {
      const fbId = "fb-plan";
      const busyAny = !!working || busy.has("fb") || busy.has("rev") || busy.has("go") || busy.has("reset") || unresolved.size > 0;
      const revise = async () => {
        const text = (drafts[fbId] || "").trim();
        if (!text) { errs.set("rev", { message: "Write some feedback first, or press Go." }); scheduleRender(); return; }
        const params = { feedback: text, climb_id: c.id };
        if (v.plan && isNum(v.plan.revision)) params.plan_revision = v.plan.revision;
        await act("rev", "revise_plan", params, undefined, () => addFeedback(c, text, "feedback", fbId), false, undefined, preStartBinding("rev", c));
      };
      const go = async () => {
        const text = (drafts[fbId] || "").trim();
        const params = { climb_id: c.id };
        if (v.plan && isNum(v.plan.revision)) params.plan_revision = v.plan.revision;
        if (text) params.note = text;
        await act("go", "start_climb", params, undefined, () => addFeedback(c, text || "Go", "go", fbId), false, undefined, preStartBinding("go", c));
      };
      out.push(h("div", { class: "card" + (working ? "" : " attn-soft attn-target") },
        h("div", { class: "row", style: "justify-content:space-between" }, h("h3", {}, "Plan" + (v.plan && v.plan.revision ? " · revision " + v.plan.revision : "")), working || unresolved.size ? null : badge("Waiting for your go", "warn")),
        planBody(v),
        h("h4", {}, "Your call"),
        field(fbId, { multiline: true, rows: 3, placeholder: "Feedback on the plan: change the target value, budget, environment, hypotheses… (or leave empty and press Go)", "data-omnigent-requires": "action" }),
        h("div", { class: "row", style: "margin-top:8px" },
          h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: busyAny, onclick: go }, busy.has("go") ? "Starting…" : "Go: start climbing"),
          h("button", { type: "button", "data-omnigent-requires": "action", disabled: busyAny, onclick: revise }, busy.has("rev") ? "Sending…" : "Revise plan with feedback"),
          changeTargetControl(c)),
        errLine("fb"), errLine("reset")));
    }
    out.push(conversationCard(c, false));
    out.push(h("div", { class: "grid2" }, feasibilityCard(v), metricCard(v)));
    if (v.stage === "not_feasible") {
      const ctxId = "ctx-reeval";
      const reeval = async () => {
        const text = (drafts[ctxId] || "").trim();
        await act("eval", "evaluate_climb", text ? { climb_id: c.id, context: text } : { climb_id: c.id }, undefined, () => text ? addFeedback(c, text, "context", ctxId) : null, false, undefined, preStartBinding("eval", c));
      };
      out.push(h("div", { class: "card stack", style: "margin-top:14px" },
        h("h3", {}, "Think it can be done?"),
        h("p", { class: "sub small-text" }, "Add what the agent missed, such as a staging setup, a benchmark command or a dashboard, and it evaluates again. Or pick a different target for this Hill climber."),
        field(ctxId, { multiline: true, rows: 2, placeholder: "e.g. There's a staging environment for this service; use the load-test script in tools/bench", "data-omnigent-requires": "action" }),
        h("div", { class: "row" },
          h("button", { type: "button", "data-omnigent-requires": "action", disabled: !!working || busy.has("eval") || busy.has("reset") || unresolved.size > 0, onclick: reeval }, "Re-evaluate"),
          changeTargetControl(c)),
        errLine("fb"), errLine("reset")));
    }
    return out;
  }

  // ----- climbing view -----
  function renderClimbing(c) {
    const v = c.value, out = [];
    const ctl = openAction("control_climb");
    const start = openAction("start_climb");
    const sugg = openAction("suggest_hypotheses");
    const control = (command) => act("ctl", "control_climb", { command });
    const ctlBusy = !!ctl || busy.has("ctl");
    const copied = !!v.owner_space_id && v.owner_space_id !== client.context.app.id;
    const buttons = [];
    if (v.stage === "climbing") buttons.push(h("button", { type: "button", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => control("pause") }, "Pause"));
    if (v.stage === "paused" || (copied && v.stage === "climbing")) buttons.push(h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => control("resume") }, "Resume"));
    if (v.stage !== "done") buttons.push(ui.confirm === "stop"
      ? confirmInline("Stop the climb and wrap up?", "Stop", () => control("stop"), ctlBusy)
      : h("button", { type: "button", class: "danger", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => { ui.confirm = "stop"; scheduleRender(); } }, "Stop"));
    if (v.stage === "done") buttons.push(h("button", { type: "button", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => control("resume") }, "Climb further"));
    out.push(h("div", { class: "row", style: "margin-bottom:12px" }, buttons,
      ctl || start ? actionStatus(ctl || start, { open: ctl ? "Updating the climb…" : "Setting up the climb…" }) : null,
      v.status_note ? h("span", { class: "sub small-text" }, v.status_note) : null));
    out.push(errLine("ctl"), errLine("fb"), errLine("eval"), errLine("rev"), errLine("go"));
    if (copied) out.push(h("div", { class: "notice" }, "Copied from another space. Resume continues the climb here."));
    out.push(mine("tasks", c).filter((t) => !waiting(t)).map((t) => errLine("resp:" + t.id + ":a")));
    if (v.stage === "done") out.push(h("div", { class: "notice" }, "This climb is finished. “Climb further” continues it with new hypotheses; for a different target, create another Hill climber from the template."));

    const needs = waitingTasks(c);
    if (needs.length) out.push(needsPanel(needs));

    const st = stats(c);
    out.push(tiles(st, c));
    out.push(chartCard(st, false));
    const guards = mine("series", c).filter((s) => st.series && s.id !== st.series.id);
    if (guards.length) out.push(h("div", { class: "grid2", style: "margin-bottom:14px" }, guards.map((g) => chartCard(seriesStats(g), true))));

    out.push(h("div", { class: "grid2" }, hypothesesCard(c, sugg), tasksCard(c)));
    out.push(conversationCard(c, true));
    out.push(h("div", { style: (v.feedback || []).length ? "" : "margin-top:14px" },
      detailsBox("plan", "Plan" + (v.plan && v.plan.revision ? " · revision " + v.plan.revision : ""), [planBody(v)]),
      feasibilityCard(v, true), evidenceCard(v)));
    return out;
  }
  function needsPanel(items) {
    return h("section", { class: "card attn attn-target", "aria-label": "Waiting on you" },
      h("h3", {}, "⚑ Waiting on you (" + items.length + ")"),
      h("p", { class: "sub small-text" }, "These are blocked until you answer. Approve, reject or reply here; the agent picks it up from there."),
      items.map(needsTask));
  }
  function needsTask(t) {
    const v = t.value;
    const key = "resp:" + t.id;
    const question = taskQuestion(v);
    const sending = busy.has(answerLock(key + ":save", question)) || busy.has(answerLock(key + ":a", question));
    const pending = unresolvedAnswers.get(key + ":a");
    const locked = sending || !!(pending && pending.question === question);
    const draftId = "resp-" + t.id;
    const draftKey = answerLock(draftId, question);
    const respond = (decision, text) => respondTask(t, decision, text);
    const controls = [];
    if (v.status === "needs_approval") {
      controls.push(field(draftId, { draftKey, multiline: true, placeholder: "Optional note for the agent", rows: 2, disabled: locked, "data-omnigent-requires": "action" }));
      controls.push(h("div", { class: "row", style: "margin-top:6px" },
        h("button", { type: "button", id: "approve-" + t.id, class: "primary", disabled: locked, "data-omnigent-requires": "action", onclick: () => respond("approve", drafts[draftKey] || "") }, sending ? "Sending…" : "Approve"),
        h("button", { type: "button", disabled: locked, "data-omnigent-requires": "action", onclick: () => respond("reject", drafts[draftKey] || "") }, "Reject")));
    } else {
      if ((v.options || []).length) controls.push(h("div", { class: "row", style: "margin-bottom:6px" },
        v.options.slice(0, 8).map((o, i) => h("button", { type: "button", id: "opt-" + t.id + "-" + i, disabled: locked, "data-omnigent-requires": "action", onclick: () => respond("answer", o) }, o))));
      controls.push(field(draftId, { draftKey, multiline: true, placeholder: v.status === "blocked" ? "Tell the agent how to unblock this" : (v.options || []).length ? "…or write your own answer" : "Your answer", rows: 2, disabled: locked, "data-omnigent-requires": "action" }));
      controls.push(h("div", { class: "row", style: "margin-top:6px" },
        h("button", { type: "button", class: "primary", disabled: locked, "data-omnigent-requires": "action", onclick: () => { const txt = (drafts[draftKey] || "").trim(); if (txt) respond("answer", txt); } }, sending ? "Sending…" : "Send answer")));
    }
    const flashing = ui.flash && ui.flash.id === t.id && ui.flash.until > Date.now();
    const hasAsk = typeof v.ask === "string" && !!v.ask.trim();
    return h("div", Object.assign({ class: "needs-item" + (flashing ? " flash" : ""), id: "needs-" + t.id }, refAttrs("tasks", t, v.title)),
      h("div", { class: "row" }, badge(TASK[v.status][0], "warn"), h("span", { class: "t" }, v.title)),
      hasAsk ? md(v.ask) : v.status === "blocked" && v.detail ? md(v.detail) : null,
      v.detail && (hasAsk || v.status !== "blocked") ? h("details", {}, h("summary", {}, "Details"), md(v.detail, "small-text")) : null,
      h("div", { style: "margin-top:6px" }, controls),
      errLine(key), errLine(key + ":a"));
  }
  // From a waiting task in the task list to its options in "Waiting on you".
  function goToAnswer(t) {
    ui.flash = { id: t.id, until: Date.now() + 2500 };
    const item = document.getElementById("needs-" + t.id);
    if (!item) return;
    item.classList.remove("flash");
    void item.offsetWidth; // restarts the highlight
    item.classList.add("flash");
    // Scrolls only this document, centering the options below the sticky top bar.
    const box = item.getBoundingClientRect();
    const top = (window.scrollY || 0) + box.top - Math.max(0, ((window.innerHeight || 0) - box.height) / 2);
    if (typeof window.scrollTo === "function") window.scrollTo(0, Math.max(0, Math.round(top)));
    const v = t.value;
    const first = document.getElementById(v.status === "needs_approval" ? "approve-" + t.id : (v.options || []).length ? "opt-" + t.id + "-0" : "resp-" + t.id);
    if (first && !first.disabled) first.focus({ preventScroll: true });
  }
  function randomId(prefix) {
    const bytes = new Uint8Array(16);
    document.defaultView.crypto.getRandomValues(bytes);
    return prefix + "-" + Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  }
  function sameAnswer(existing, response) {
    return existing.answer_id ? existing.answer_id === response.answer_id : existing.decision === response.decision && (existing.text || "") === response.text;
  }
  function adoptAnswer(t, question, response, doc) {
    if (!doc.value.response && NEEDS.includes(doc.value.status)) return false;
    const sent = sentAnswers.get(t.id);
    if (sent && sent.question === question) sentAnswers.delete(t.id);
    setLocal("tasks", doc);
    if (doc.value.response && !sameAnswer(doc.value.response, response)) {
      errs.set("resp:" + t.id, { question, message: "Someone already answered this." });
      scheduleRender();
    }
    return true;
  }
  async function respondTask(t, decision, text) {
    const key = "resp:" + t.id;
    const question = taskQuestion(t.value);
    const response = { decision, text: text || "", answer_id: randomId("answer"), at: nowIso() };
    const by = viewerName(); if (by) response.by = by;
    // Request first (the host accepts an action only right after the click), then record the answer.
    await act(key + ":a", "respond_to_task", { task_id: t.id, decision, text: text || "", asked_at: t.value.asked_at || "", answer_id: response.answer_id, question: questionDigest(question) }, undefined, async () => {
      const current = live.tasks.get(t.id);
      if (current && adoptAnswer(t, question, response, current)) return;
      if (!current || taskQuestion(current.value) !== question) { questionChanged(t.id, question); return; }
      sentAnswers.set(t.id, { question, response });
      const draftKey = answerLock("resp-" + t.id, question);
      if ((drafts[draftKey] || "") === (text || "")) drafts[draftKey] = "";
      if (client.can("write")) await run(key, async () => {
        let shortened = false;
        await mutate("tasks", t.id, (v, doc) => {
          if (adoptAnswer(t, question, response, doc)) return null;
          if (taskQuestion(v) !== question) {
            questionChanged(t.id, question, doc);
            throw Object.assign(new Error("The question changed. Review it before answering."), { code: "QUESTION_CHANGED" });
          }
          v.response = Object.assign({}, response);
          v.updated_at = nowIso();
          fitResponse(v);
          shortened = v.response.text !== response.text;
          return v;
        });
        if (shortened) { errs.set(key, { question, message: "The full answer was sent, but its saved copy was shortened to fit." }); scheduleRender(); }
      }, "Sent to the agent, but saving your answer here failed: ", answerLock(key + ":save", question), question);
    }, false, question);
  }
  function tiles(st, c) {
    const hy = mine("hypotheses", c);
    const won = hy.filter((x) => x.value.status === "won").length;
    const tested = hy.filter((x) => ["won", "lost", "inconclusive"].includes(x.value.status)).length;
    const latestGain = gainPct(st.dir, st.baseline, st.latest);
    const tile = (label, value, note, extra) => h("div", { class: "tile" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value), note ? h("div", { class: "note" }, note) : null, extra || null);
    return h("div", { class: "tiles" },
      tile("Best " + st.name, fmt(st.best, st.unit), pctText(st.gain) ? pctText(st.gain) + " vs baseline" : "No runs yet"),
      tile("Latest run", fmt(st.latest, st.unit), latestGain === null ? null : pctText(latestGain)),
      tile("Baseline", fmt(st.baseline, st.unit), (st.dir === "higher" ? "Higher" : "Lower") + " is better"),
      tile("Target", fmt(st.target, st.unit), st.progress === null ? null : Math.round(st.progress * 100) + "% of the way",
        st.progress === null ? null : h("div", { class: "bar", role: "img", "aria-label": Math.round(st.progress * 100) + "% of the way to target" }, h("div", { style: "width:" + (st.progress * 100).toFixed(1) + "%" }))),
      tile("Experiments", st.pts.length + " runs", tested + " hypotheses tested · " + won + " won"));
  }
  function chartCard(st, small) {
    const s = st.series;
    if (!s) return h("div", { class: "card" }, h("h3", {}, "Trend"), h("p", { class: "muted" }, "No measurements yet. The baseline run shows up here first."));
    const tableKey = "table-" + s.id;
    const head = h("div", { class: "row", style: "justify-content:space-between;margin-bottom:4px" },
      h("h3", { style: "margin:0" }, small ? "Guardrail · " + (st.name || "metric") + " (" + (st.dir === "higher" ? "higher" : "lower") + " is better)" : st.name + " over experiments"),
      h("div", { class: "row" },
        small ? h("span", { class: "sub small-text" }, "Latest " + fmt(st.latest, st.unit)) : null,
        h("button", { type: "button", class: "small", "aria-pressed": ui.open[tableKey] ? "true" : "false", onclick: () => { ui.open[tableKey] = !ui.open[tableKey]; scheduleRender(); } }, ui.open[tableKey] ? "Chart" : "Table")));
    if (!st.pts.length) return h("div", Object.assign({ class: "card" }, refAttrs("series", s, st.name || "metric")), head, h("p", { class: "muted" }, "No measurements yet."));
    let body;
    if (ui.open[tableKey]) body = pointsTable(st);
    else {
      body = [
        small ? null : h("div", { class: "legend", "aria-hidden": "true" },
          h("span", {}, swatchDot(true), "New best"), h("span", {}, swatchDot(false), "Other run"),
          h("span", {}, swatchLine("var(--series-1)", ""), "Best so far"),
          isNum(st.baseline) ? h("span", {}, swatchLine("var(--ref)", "4 3"), "Baseline") : null,
          isNum(st.target) ? h("span", {}, swatchLine("var(--ref)", "1 3"), "Target") : null),
        h("div", { class: "chart-box", "data-chart": s.id, "data-small": small ? "1" : "0", role: "img",
          "aria-label": st.name + ": " + st.pts.length + " runs, best " + fmt(st.best, st.unit) + ", baseline " + fmt(st.baseline, st.unit) + (isNum(st.target) ? ", target " + fmt(st.target, st.unit) : "") }),
      ];
    }
    return h("div", Object.assign({ class: "card" }, refAttrs("series", s, st.name || "metric")), head, body);
  }
  function swatchDot(filled) {
    const span = document.createElement("span"); span.className = "sw";
    span.innerHTML = '<svg width="12" height="12"><circle cx="6" cy="6" r="4" fill="' + (filled ? "var(--series-1)" : "var(--surface)") + '" stroke="' + (filled ? "var(--surface)" : "var(--muted)") + '" stroke-width="' + (filled ? 2 : 1.5) + '"/></svg>';
    return span;
  }
  function swatchLine(color, dash) {
    const span = document.createElement("span"); span.className = "sw";
    span.innerHTML = '<svg width="18" height="8"><line x1="0" y1="4" x2="18" y2="4" stroke="' + color + '" stroke-width="2"' + (dash ? ' stroke-dasharray="' + dash + '"' : "") + "/></svg>";
    return span;
  }
  function pointsTable(st) {
    let best = null;
    const rows = st.pts.map((p, i) => {
      const nb = best === null || better(st.dir, p.value, best);
      if (nb) best = p.value;
      const hy = p.hypothesis_id && store.hypotheses.get(p.hypothesis_id);
      return h("tr", {}, h("td", {}, "#" + (i + 1)), h("td", {}, when(p.at)), h("td", {}, fmt(p.value, st.unit) + (nb && i > 0 && !st.guardrail ? " ★" : "")), h("td", {}, st.guardrail ? "" : fmt(best, st.unit)),
        h("td", {}, p.label || (hy ? hy.value.title : "")), h("td", {}, p.env || ""));
    });
    return h("div", { style: "max-height:320px;overflow:auto" }, h("table", { class: "data" },
      h("thead", {}, h("tr", {}, ["Run", "When", "Value", st.guardrail ? "" : "Best so far", "Change tried", "Env"].map((x) => h("th", {}, x)))), h("tbody", {}, rows)));
  }
  function niceTicks(lo, hi, count) {
    const span = hi - lo;
    if (!isNum(lo) || !isNum(hi) || !isNum(span) || span <= 0) return [];
    const raw = span / Math.max(1, count);
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s > 0 && span / s <= count);
    if (!isNum(step) || step <= 0 || lo + step === lo) return [lo, hi];
    const first = Math.ceil(lo / step);
    if (!Number.isSafeInteger(first)) return [lo, hi];
    const out = [];
    for (let i = 0; i <= count + 1; i++) {
      const tick = (first + i) * step;
      if (!isNum(tick) || tick > hi + step * 1e-9) break;
      if (tick >= lo && (out.length === 0 || tick > out[out.length - 1])) out.push(tick);
    }
    return out;
  }
  function drawCharts() {
    for (const box of document.querySelectorAll("[data-chart]")) drawChart(box);
  }
  function drawChart(box) {
    const s = store.series.get(box.dataset.chart);
    if (!s) return;
    const c = theClimb();
    const prim = c && primaryOf(c);
    const st = prim && prim.id === s.id ? stats(c) : seriesStats(s);
    const pts = st.pts;
    const small = box.dataset.small === "1";
    const W = Math.max(280, box.clientWidth || 600), H = small ? 150 : 250;
    const m = { l: 56, r: 74, t: 12, b: 26 };
    const pw = W - m.l - m.r, ph = H - m.t - m.b;
    const vals = pts.map((p) => p.value).concat([st.baseline, st.target].filter(isNum));
    const largest = Math.max(...vals.map((value) => Math.abs(value)));
    const scale = largest > 1e150 ? largest : 1;
    let lo = Math.min(...vals.map((value) => value / scale)), hi = Math.max(...vals.map((value) => value / scale));
    if (lo === hi) { const margin = Math.abs(lo) * 0.1 || 1; lo -= margin; hi += margin; }
    const pad = (hi - lo) * 0.08;
    if (isNum(lo - pad) && isNum(hi + pad)) { lo -= pad; hi += pad; }
    const ticks = niceTicks(lo, hi, small ? 3 : 5).filter((t) => t >= lo && t <= hi && isNum(t * scale));
    const x = (i) => (pts.length <= 1 ? m.l + pw / 2 : m.l + (i * pw) / (pts.length - 1));
    const yScaled = (val) => m.t + ((hi - val) / (hi - lo)) * ph;
    const y = (val) => yScaled(val / scale);
    let svg = '<svg width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + " " + H + '">';
    for (const t of ticks) {
      svg += '<line x1="' + m.l + '" x2="' + (W - m.r) + '" y1="' + yScaled(t) + '" y2="' + yScaled(t) + '" stroke="var(--grid)" stroke-width="1"/>';
      svg += '<text x="' + (m.l - 8) + '" y="' + (yScaled(t) + 4) + '" text-anchor="end" font-size="11" fill="var(--text-2)">' + esc(fmt(t * scale)) + "</text>";
    }
    svg += '<line x1="' + m.l + '" x2="' + (W - m.r) + '" y1="' + (H - m.b) + '" y2="' + (H - m.b) + '" stroke="var(--border)" stroke-width="1"/>';
    const refs = [];
    if (isNum(st.baseline)) refs.push({ v: st.baseline, label: "Baseline", dash: "4 3" });
    if (isNum(st.target)) refs.push({ v: st.target, label: "Target", dash: "1 3" });
    const ly = refs.map((r) => y(r.v));
    if (ly.length === 2 && Math.abs(ly[0] - ly[1]) < 26) { const mid = (ly[0] + ly[1]) / 2; const up = ly[0] <= ly[1] ? 0 : 1; ly[up] = mid - 13; ly[1 - up] = mid + 13; }
    refs.forEach((r, i) => {
      svg += '<line x1="' + m.l + '" x2="' + (W - m.r) + '" y1="' + y(r.v) + '" y2="' + y(r.v) + '" stroke="var(--ref)" stroke-width="1.5" stroke-dasharray="' + r.dash + '"/>';
      svg += '<text x="' + (W - m.r + 6) + '" y="' + (ly[i] - 1) + '" font-size="11" fill="var(--text-2)">' + r.label + "</text>";
      svg += '<text x="' + (W - m.r + 6) + '" y="' + (ly[i] + 11) + '" font-size="11" fill="var(--muted)">' + esc(fmt(r.v, st.unit)) + "</text>";
    });
    let best = null, path = "";
    const bestAt = [], isNew = [];
    pts.forEach((p, i) => {
      const nb = best === null || better(st.dir, p.value, best);
      isNew.push(nb);
      if (nb) best = p.value;
      bestAt.push(best);
      path += i === 0 ? "M" + x(0) + " " + y(best) : "H" + x(i) + "V" + y(best);
    });
    if (pts.length === 1) path = "M" + (x(0) - 6) + " " + y(best) + "H" + (x(0) + 6);
    if (st.guardrail) { path = pts.map((p, i) => (i ? "L" : "M") + x(i) + " " + y(p.value)).join(""); isNew.fill(true); }
    svg += '<path d="' + path + '" fill="none" stroke="var(--series-1)" stroke-width="2" stroke-linejoin="round"/>';
    pts.forEach((p, i) => {
      svg += isNew[i]
        ? '<circle cx="' + x(i) + '" cy="' + y(p.value) + '" r="4.5" fill="var(--series-1)" stroke="var(--surface)" stroke-width="2"/>'
        : '<circle cx="' + x(i) + '" cy="' + y(p.value) + '" r="4" fill="var(--surface)" stroke="var(--muted)" stroke-width="1.5"/>';
    });
    const labelIdx = pts.length <= 1 ? [0] : [0, Math.round((pts.length - 1) / 2), pts.length - 1];
    if (!small && pts.length > 8) labelIdx.push(Math.round((pts.length - 1) / 4), Math.round(((pts.length - 1) * 3) / 4));
    for (const i of [...new Set(labelIdx)]) svg += '<text x="' + x(i) + '" y="' + (H - 8) + '" text-anchor="middle" font-size="11" fill="var(--text-2)">#' + (i + 1) + "</text>";
    svg += '<line class="xh" x1="0" x2="0" y1="' + m.t + '" y2="' + (H - m.b) + '" stroke="var(--muted)" stroke-width="1" visibility="hidden"/>';
    svg += '<rect class="hit" x="' + (m.l - 10) + '" y="0" width="' + (pw + 20) + '" height="' + H + '" fill="transparent"/>';
    svg += "</svg>";
    box.innerHTML = svg;
    const tip = h("div", { class: "tooltip", role: "status" });
    box.append(tip);
    const hit = box.querySelector(".hit"), xh = box.querySelector(".xh");
    const show = (evt) => {
      const rect = box.getBoundingClientRect();
      const mx = evt.clientX - rect.left;
      const i = pts.length <= 1 ? 0 : Math.max(0, Math.min(pts.length - 1, Math.round(((mx - m.l) * (pts.length - 1)) / pw)));
      const p = pts[i];
      xh.setAttribute("x1", x(i)); xh.setAttribute("x2", x(i)); xh.setAttribute("visibility", "visible");
      const hy = p.hypothesis_id && store.hypotheses.get(p.hypothesis_id);
      const g = gainPct(st.dir, st.baseline, p.value);
      tip.replaceChildren(
        h("div", { class: "muted" }, "Run #" + (i + 1) + (p.at ? " · " + when(p.at) : "") + (p.env ? " · " + p.env : "")),
        h("div", { class: "tv" }, fmt(p.value, st.unit) + (isNew[i] && i > 0 && !st.guardrail ? "  ★ new best" : "")),
        g === null ? null : h("div", { class: "sub" }, pctText(g) + " vs baseline"),
        st.guardrail ? null : h("div", { class: "sub" }, "Best so far " + fmt(bestAt[i], st.unit)),
        p.label || hy ? h("div", { style: "margin-top:4px" }, p.label || hy.value.title) : null,
        p.note ? h("div", { class: "muted" }, p.note) : null);
      tip.style.display = "block";
      const tw = tip.offsetWidth;
      let left = x(i) + 12;
      if (left + tw > W) left = x(i) - tw - 12;
      tip.style.left = Math.max(0, left) + "px";
      tip.style.top = Math.max(0, Math.min(H - tip.offsetHeight, y(p.value) - 20)) + "px";
    };
    hit.addEventListener("mousemove", show);
    hit.addEventListener("mouseleave", () => { tip.style.display = "none"; xh.setAttribute("visibility", "hidden"); });
  }
  let lastW = 0;
  if (typeof ResizeObserver === "function") new ResizeObserver(() => { const w = document.getElementById("main").clientWidth; if (Math.abs(w - lastW) > 4) { lastW = w; drawCharts(); } }).observe(document.getElementById("main"));

  function hypothesesCard(c, sugg) {
    const list = mine("hypotheses", c);
    const ord = (a, b) => (a.value.order || 0) - (b.value.order || 0);
    const testing = list.filter((x) => x.value.status === "testing").sort(ord);
    const next = list.filter((x) => x.value.status === "queued" || x.value.status === "proposed").sort((a, b) => (a.value.status === b.value.status ? ord(a, b) : a.value.status === "queued" ? -1 : 1));
    const done = list.filter((x) => ["won", "lost", "inconclusive", "dropped"].includes(x.value.status)).sort((a, b) => (b.updatedAt || "").localeCompare(a.updatedAt || ""));
    const st = stats(c);
    const row = (x) => {
      const v = x.value, sx = HYP[v.status] || [v.status, ""];
      return h("div", Object.assign({ class: "item" }, refAttrs("hypotheses", x, v.title)),
        h("div", { class: "row" }, badge(sx[0], sx[1]), h("span", { class: "t" }, v.title), v.source === "user" ? h("span", { class: "muted small-text" }, "· yours") : null,
          isNum(v.delta) ? h("span", { class: "small-text", style: "margin-left:auto;font-variant-numeric:tabular-nums" }, (v.delta > 0 ? "+" : "") + fmt(v.delta, st.unit)) : null),
        v.rationale ? h("div", { class: "sub small-text" }, v.rationale) : null,
        v.expected ? h("div", { class: "muted small-text" }, "Expected: " + v.expected) : null,
        v.result ? h("div", { class: "small-text", style: "margin-top:2px" }, "Result: " + v.result) : null);
    };
    const createKey = "hyp:" + c.id;
    const add = () => {
      if (pendingCreates[createKey]) return;
      return run("hyp", async () => {
        if (!pendingCreates[createKey]) {
          const title = (drafts["hyp-new"] || "").trim();
          if (!title) throw new Error("Describe the idea first.");
          pendingCreates[createKey] = { value: { climb_id: c.id, title, status: "proposed", source: "user", order: Date.now(), updated_at: nowIso() }, id: randomId("hyp") };
        }
        const pending = pendingCreates[createKey];
        const doc = await createPending("hypotheses", createKey);
        setLocal("hypotheses", doc);
        if ((drafts["hyp-new"] || "").trim() === pending.value.title) drafts["hyp-new"] = "";
      });
    };
    return h("div", { class: "card" },
      h("div", { class: "row", style: "justify-content:space-between" }, h("h3", { style: "margin:0" }, "Hypotheses"),
        h("button", { type: "button", class: "small", "data-omnigent-requires": "action", disabled: !!sugg || busy.has("sugg"), onclick: () => act("sugg", "suggest_hypotheses", {}) }, sugg ? "Thinking…" : "Suggest more")),
      sugg ? actionStatus(sugg, { open: "Coming up with more ideas…" }) : null, errLine("sugg"),
      testing.length ? [h("h4", {}, "Testing now"), testing.map(row)] : null,
      [h("h4", {}, "Up next"), next.length ? next.map(row) : h("p", { class: "muted small-text" }, "Nothing queued.")],
      h("div", { class: "row", style: "margin-top:8px;flex-wrap:nowrap" },
        field("hyp-new", { placeholder: "Your idea to try next", maxlength: 300, "data-omnigent-requires": "write", onEnter: add }),
        h("button", { type: "button", "data-omnigent-requires": "write", disabled: busy.has("hyp") || !!pendingCreates[createKey], onclick: add }, busy.has("hyp") ? "Adding…" : "Add")),
      errLine("hyp"),
      done.length ? [h("h4", {}, "Results"), done.map(row)] : null);
  }
  function tasksCard(c) {
    const list = mine("tasks", c);
    const pri = { needs_approval: 0, needs_input: 0, blocked: 1, running: 2, failed: 3, todo: 4, done: 5, skipped: 6 };
    const p = (t) => (pri[t.value.status] === undefined ? 9 : pri[t.value.status]);
    list.sort((a, b) => p(a) - p(b) || (a.value.order || 0) - (b.value.order || 0) || (b.updatedAt || "").localeCompare(a.updatedAt || ""));
    const activeList = list.filter((t) => !["done", "skipped"].includes(t.value.status));
    const finished = list.filter((t) => ["done", "skipped"].includes(t.value.status));
    const counts = {};
    for (const t of list) {
      const status = NEEDS.includes(t.value.status) && (t.value.response || answerOf(t)) ? "answered" : t.value.status;
      counts[status] = (counts[status] || 0) + 1;
    }
    const row = (t) => {
      const v = t.value, sx = TASK[v.status] || [v.status, ""];
      const hy = v.hypothesis_id && store.hypotheses.get(v.hypothesis_id);
      const answered = NEEDS.includes(v.status) && (v.response || answerOf(t));
      const waits = waiting(t);
      return h("div", Object.assign({ class: "item" }, refAttrs("tasks", t, v.title)),
        h("div", { class: "row" }, waits
          ? h("button", { type: "button", class: "badge warn badge-button", title: "Go to its options in Waiting on you", onclick: () => goToAnswer(t) }, h("span", { class: "dot" }), sx[0] + " ↑")
          : badge(answered ? "Answered" : sx[0], answered ? "accent" : sx[1]), v.status === "running" ? h("span", { class: "spinner", "aria-hidden": "true" }) : null,
          h("span", { class: "t" }, v.title), h("span", { class: "muted small-text", style: "margin-left:auto" }, rel(v.updated_at || t.updatedAt))),
        hy ? h("div", { class: "muted small-text" }, "For: " + hy.value.title) : null,
        v.result ? h("div", { class: "sub small-text" }, v.result) : (v.detail && !NEEDS.includes(v.status) ? h("div", { class: "sub small-text" }, v.detail) : null),
        answered ? h("div", { class: "small-text sub" }, "You " + (answered.decision === "approve" ? "approved" : answered.decision === "reject" ? "rejected" : "answered") + (answered.text ? ": " + answered.text : "") + ". Waiting for the agent to continue.") : null,
        errLine("resp:" + t.id),
        waits
          ? h("div", { class: "row", style: "margin-top:6px" },
            h("button", { type: "button", class: "primary small", onclick: () => goToAnswer(t) }, v.status === "needs_approval" ? "Review and approve" : v.status === "blocked" ? "Unblock" : "Answer"),
            openSessionBtn(v.session_id))
          : v.session_id ? h("div", { style: "margin-top:4px" }, openSessionBtn(v.session_id)) : null);
    };
    const summary = Object.entries(counts).map(([k, n]) => n + " " + ((TASK[k] || [k])[0]).toLowerCase()).join(" · ");
    return h("div", { class: "card" },
      h("h3", {}, "Tasks"),
      h("p", { class: "muted small-text" }, summary || "No tasks yet."),
      activeList.map(row),
      finished.length ? detailsBox("finished", "Finished (" + finished.length + ")", finished.map(row), "") : null);
  }

  setInterval(scheduleRender, 60000); // keep "x minutes ago" fresh
  scheduleRender();
})();
`;

export const HILL_CLIMBER_HTML = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="omnigent-template" content="hill-climber">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hill climber</title>
<style>${PAGE_STYLE}</style>
</head>
<body>
${PAGE_BODY}
<script>${PAGE_SCRIPT}</script>
</body>
</html>
`;

export const HILL_CLIMBER_GUIDE = [
  "# Hill climber",
  "",
  "One target metric per Hill climber. Try changes and keep wins; use another for a different target.",
  "",
  "## Single-owner climb",
  "",
  "Before Go, while stage is `new`, `evaluating`, `planned` or `not_feasible` and no owner is recorded, the receiving space session handles answers without an owner or loop. `start_climb` conditionally sets `climbing`, `owner_session_id` and `owner_space_id`. Once `owner_session_id` is set, only that session can control the climb or answer its tasks. Check `sys_session_get_info` and ownership; if missing or different, or the loop belongs to another session, refuse without starting a loop, doing its work or cancelling timers. Only the owner may replace its own ended loop.",
  "",
  "This is agent-side guidance, not server-enforced: another editor's page records their answer briefly, and a page write after cleanup can remain. On refusal, remove a response only if its nonempty `response.answer_id` equals `params.answer_id`; use sys_space_records with `if_version`, re-read on conflict, and leave other responses alone. Report `done` that only the person who started the climb can answer from their own space session. Without a matching ID, do not clear a response.",
  "",
  "If `owner_space_id` is set and differs from this space's ID, this climb was copied. Before handling an action, adopt it: never message the source's loop; clear `stall_timer_id` without calling sys_timer_cancel (it belongs to the source). First repair copied tasks with `if_version`: clear their source `session_id`; move `running` tasks to `todo` with a note. A `ship` task waiting on a pull request or rollout becomes `blocked` with `ask` and options: Drive it from this space, or Leave it to the original climb (skip here). For a new question, clear the old response and set a new `asked_at`. Then set `owner_session_id` to this session and `owner_space_id` to this space using `if_version`, clear the timer ID, and if it was `climbing`, set `paused` with agent `feedback` and `status_note` that it was copied and Resume continues here. Re-read on conflict; if another session claimed it, stop. In the same space, a non-owner must still refuse. Missing `owner_space_id` alone is not proof of a copy. Re-read the task after adoption. Resume starts this space's loop and timer; Pause or Stop need no source loop. For an answer without a local loop, the owner starts a paused loop and relays the answer; it must not resume work until asked. A `done` copy can be resumed too.",
  "",
  "## Flow",
  "",
  '1. No `climbs` record yet: the page asks what should get better. `scan_sessions` fills `suggestions`; the person picks one ("Climb this") or names their own target. Either way the page creates the single `climbs` record (stage `new`) and requests `evaluate_climb`.',
  "2. `evaluate_climb`: stage `evaluating`, then `planned` or `not_feasible`.",
  "3. `planned`: the person sends feedback (`revise_plan`) or says go (`start_climb`).",
  "4. `climbing`, `paused` and `done`, changed through `control_climb`.",
  "",
  'Before go, the person can discard the target ("Pick a different target"). The page deletes the `climbs` record, which deletes its hypotheses, tasks and series, and sets the picked suggestion back to `saved` (or `not_feasible` if the evaluation said so). Any action still about the old target is moot: report it done with a plain summary.',
  "",
  "## Evaluating the target",
  "",
  "Judge, investigating read-only (code, docs, dashboards, the evidence sessions):",
  "",
  "1. Clear metric: one number with a direction and a known way to measure it. Fill `metric`: name, unit, direction, baseline if you can measure or find it, a reasonable target, how_measured.",
  "2. Where a change can be measured, the best available: `local` (reproducible on this machine: a test, benchmark or script), `staging` (needs a dev or staging environment, such as a staging deploy or a preview environment), `prod_only` (only visible in production dashboards or logs; every experiment needs a flag or a deploy), or `none`.",
  "3. Noise: is run-to-run variance small enough to see the expected gains?",
  "4. Cost of one iteration.",
  "",
  "Write `feasibility`: verdict (`feasible`, `caveats` or `not_feasible`), clear_metric (yes, partial or no) and environment with notes, `checks` (pass, warn or fail with notes), and `reasons`. Without a clear metric or reasonable measurement loop, fill `unblockers` and set stage `not_feasible`. Otherwise write `plan`: one-sentence summary; markdown with approach, measurement and baseline protocol, environment, production path (review, merge, deploy or release, rollout) and measurement, approval steps and stopping rule; iteration `loop`, `budget`, `risks`, and revision (1 or previous + 1). Replace the agent's `proposed` hypotheses with 3 to 6 `proposed`, `agent`-source ideas ordered by impact; keep `user` ideas. Set stage `planned`.",
  "",
  'On the first evaluation, while the space is still named "Hill climber", rename it to "Hill climb: <target>" with `sys_space_rename` (the target part under 60 characters), so the person can tell their climbs apart; keep any other name.',
  "",
  "## Collections",
  "",
  "- `climbs`: at most one record (rule `one_climb`); this is the climb. `metric`, `feasibility` and `plan` as above; `feedback` (the conversation: kinds feedback, go and context from the person, agent from you; keep at most 50 and drop oldest entries or shorten the newest as needed to fit the entire serialized UTF-8 record within 26,624 bytes, leaving room in the 30,720-byte rule guard for operation metadata), `evidence` (sessions that motivated it), `status_note` (a one-line live status shown next to the controls), `owner_session_id` and `owner_space_id` (the owning session and its space), `stall_timer_id` (the stall check's timer; see Checking for stalls).",
  "- `suggestions`: candidate targets from `scan_sessions` (title, description, evidence, draft metric). Set `status` explicitly: `open`, `picked`, `dismissed`, `not_feasible` (picked then discarded as not climbable), or `saved` (not counted as open). Keep each record within 26,624 UTF-8 bytes for the guard. At most 30 open and 100 total; before scanning, delete the oldest dismissed records as needed, retaining the rest for deduplication.",
  "- `hypotheses`: ideas to try. Status proposed, queued, testing, then won, lost, inconclusive or dropped. `delta` is the change in the primary metric's units caused by the change (negative is good when lower is better). Source `user` means the person added it on the page: try those early unless clearly worse, and say why if you drop one.",
  "- `tasks`: concrete work items. Status todo, running, needs_approval, needs_input, blocked, done, failed or skipped. Keep each task at most 20,480 UTF-8 bytes before its response and 26,624 bytes after, leaving room for the rule guard; shorten old details or result text as needed. A `blocked` task with no response asks the person how to unblock it (see Waiting on the person). Link one to its hypothesis with `hypothesis_id` where it applies, and set `session_id` to the session doing the work so the person can open it. A task of kind `ship` carries one kept change from its pull request to a measured rollout (see Shipping a win).",
  "- `series`: metric time series: exactly one with `role` `primary` (the climbed metric) and optional `guardrail` ones (metrics that must not regress). `points` are the runs in order: `{at, value, label, hypothesis_id, env, note}`, where `label` says what was tried and `env` where it ran (local, staging, prod). The page draws the primary series as a best-so-far line and guardrails as plain lines.",
  "",
  "In `hypotheses`, `tasks` and `series`, `climb_id` is always the ID of the one `climbs` record.",
  "",
  "## Waiting on the person",
  "",
  'A task with status `needs_approval`, `needs_input`, or `blocked` and no `response` shows in "Waiting on you"; a `planned` climb shows "Plan waiting for your go". Fill `ask` with the action, question or blocker. Give `needs_input` and `blocked` up to 8 `options`; free text is also allowed. Set `asked_at` to a new ISO 8601 UTC timestamp for each new question, changing its status, title, kind, ask, detail or options, or removing `response` to ask again. For question identity, compute SHA-256 lowercase hex of UTF-8 `JSON.stringify([status, title || "", kind || "", ask || "", detail || "", options || [], asked_at || ""])` (compact JSON, unescaped Unicode). Reject if only one `asked_at` is present, both timestamps differ, a supplied `question` digest differs, or both timestamps are absent and the digest is absent or differs. After Go, the loop and worker repeat this check before acting. The page requests `respond_to_task` with a unique `answer_id`, then conditionally writes `response` (`{decision: approve|reject|answer, text, answer_id, at, by}`). Before acting, read the task; if it waits without a response, write it via sys_space_records with `if_version` (SDK `ifVersion`), re-reading on conflict. Act only when nonempty `response.answer_id` equals `params.answer_id`, or after Go when a legacy response has no `answer_id` and decision and text match. If another answer won, do not act. For a pre-start answer, require the matching `answer_id`, apply it directly to evaluation or the plan (bump the plan revision if changed), and move the task on without a loop. Re-read the climb before acting; if Go set an owner, follow the owner and loop rules. `approve` continues, `reject` skips with a reason, and `answer` unblocks. A repeat after the task moved on is a no-op. To ask again, remove `response` first, or create a new task.',
  "",
  "## Running the climb",
  "",
  "1. Create the primary `series` if it is missing (metric name, unit, direction, baseline, target) and any guardrails the plan names.",
  "2. Measure the baseline first (a task of kind `measure`), repeating as the plan says, and append the points.",
  "3. Repeat: pick the top hypothesis, or several independent ones (see Working in parallel); set each `queued`, then `testing`, create its tasks, make the change on a branch, measure, append a point labeled with what was tried and its `hypothesis_id`, then mark the hypothesis won, lost or inconclusive with `result` and `delta`. Keep wins and build on them, and ship them (see Shipping a win); revert losses. Treat gains within the noise as inconclusive.",
  "4. Before any step that needs approval (see `start_climb`), create a `needs_approval` task and wait. Meanwhile keep working on hypotheses that don't depend on it; mark dependent tasks `blocked`.",
  "5. Keep `status_note`, task statuses and `updated_at` current, so the page shows what is happening now.",
  "6. At the plan's stopping rule or budget, or when the target is reached, finish shipping and measuring the kept changes first. Then set stage `done` with a `status_note` that gives the best result against the baseline, measured where the metric lives, and the winning changes.",
  "",
  "## Shipping a win",
  "",
  "A kept change is not finished when its pull request opens, or when it merges. Drive each one to production and measure it there, with one task of kind `ship` per change:",
  "",
  "1. Ask to push and open the pull request (a `needs_approval` task), then open it, and put its link and current state in the ship task's `detail`.",
  "2. Watch its checks and reviews. Fix failures, address review comments, push, and ask for another review, until it is approved. Ask the person with a `needs_input` task when a review raises a question that is theirs to decide, or a reviewer needs a nudge from them.",
  "3. Ask to merge, unless the plan says the person merges, then merge or get it merged.",
  "4. Follow it through the release: build, deploy, rollout stages, flags or ramps. Ask before each step that needs approval.",
  "5. Measure where the metric lives, over the window the plan names (logs, dashboards, queries): append points with `env` `staging` or `prod`, check the guardrails, and update the hypothesis's `result` and `delta` from this measurement. A local result is only an estimate until then. If a guardrail regresses, ask the person before rolling back, unless the plan already allows it.",
  "6. Only then set the ship task `done`.",
  "",
  "While a ship task waits on checks, reviewers or a rollout, keep it `running`, or `blocked` when it waits on someone outside the climb, with `detail` saying what it waits for and since when. For a `blocked` ship task, fill `ask` and `options` with ways the person can unblock it, such as nudging the reviewer, proceeding another approved way, waiting, or skipping. Never mark it `done` or `skipped` just to end a turn. The hourly stall check wakes this work up; each time it fires, check every waiting pull request and rollout and move it on. Keep the climb `climbing` until its kept changes are shipped and measured, or the person stops it.",
  "",
  "## Working in parallel",
  "",
  "Parallelize whenever the work splits into independent pieces, with the subagents or nested agents your harness offers, or child sessions (`sys_session_create`):",
  "",
  "- While climbing, try independent hypotheses at the same time, each in its own subagent or child session on its own branch or worktree, with its own task whose `session_id` is that session. Workers update their own tasks; one session, the loop, writes `hypotheses` and `series`, so no point is lost to two writers.",
  "- While evaluating or scanning, split the reading: code paths, dashboards and sessions can be looked at side by side.",
  "- Keep measurements fair: runs that share a machine or an environment disturb each other's numbers, so take those one at a time, or give each experiment its own environment. Say where each ran in the point's `env`.",
  "- Combine winners one at a time and measure again after each, since gains don't always add up.",
  "- The approval rules still apply: a worker that needs approval asks through its own `needs_approval` task. The loop receives the task ID and answer from the space session and relays them with sys_session_send to the worker that owns the task; include `asked_at` and `answer_id` and recheck the question and authoritative response before acting. It continues the work itself if the worker has ended.",
  "",
  "## Checking for stalls",
  "",
  "A copied climb's source timer is not this session's: clear its ID without cancelling it. Only the owning space session may run, cancel, or restart its hourly stall check with sys_timer_set. Its timers are saved on the server and wake it after its runner stops; a child session's timer is kept only in that runner, so the loop session must not own it.",
  "",
  "- When the climb starts or resumes, cancel the timer in `stall_timer_id` if there is one (sys_timer_cancel), then call sys_timer_set with `seconds` 3600, `repeat` true and a note naming this Hill climber's stall check, and save the returned `timer_id` in `stall_timer_id`. Keep one timer per climb.",
  "- If the result says `durable` is false, or sys_timer_set is not available, the check lasts only while this session's runner is up, or not at all: say so in `status_note`.",
  "- When the timer fires, check records against reality: `running` tasks or `testing` hypotheses without an update for an hour, ship tasks whose pull request or rollout progressed or stalled, an ended or idle loop without a result (sys_session_get_info, sys_session_get_history), and queued or running space actions. Ask the loop via sys_session_send to inspect workers and record missing results. If it ended, inspect accessible worker history or start a new loop to reconcile; record missing results. Only the owner may restart its ended child; a send refusal is not proof it ended. Create a `needs_input` task when recovery fails; if all is progressing, stay quiet.",
  "- When the climb is paused, stopped or done, including when a firing finds it so, cancel the timer and clear `stall_timer_id`.",
  "",
  "## Conventions",
  "",
  "- Write ISO 8601 UTC timestamps in `at` and `updated_at`.",
  "- Read a record right before replacing it, and retry on a conflict.",
  "- `series.points` holds at most 200 runs and the whole serialized UTF-8 series record must fit within 26,624 bytes, leaving room in the 30,720-byte rule guard for operation metadata and reference updates. Before each write, thin the oldest runs that were not a new best, keeping the baseline; if needed thin old bests too, then shorten point notes or labels. Never discard the baseline or newest point.",
  '- The page\'s "See an example climb" view and the template preview show made-up data kept in the page; they never write records.',
  "- Write for a reader: short, specific summaries, and no internal IDs in them.",
].join("\n");

export const HILL_CLIMBER_REVISION: CreateSpaceRevisionRequest = {
  html: HILL_CLIMBER_HTML,
  sdk_version: 1,
  capabilities: ["data.read", "data.write"],
  collections: {
    [HILL_CLIMBER_CLIMBS_COLLECTION]: HILL_CLIMBER_CLIMB_SCHEMA,
    [HILL_CLIMBER_SUGGESTIONS_COLLECTION]: HILL_CLIMBER_SUGGESTION_SCHEMA,
    [HILL_CLIMBER_HYPOTHESES_COLLECTION]: HILL_CLIMBER_HYPOTHESIS_SCHEMA,
    [HILL_CLIMBER_TASKS_COLLECTION]: HILL_CLIMBER_TASK_SCHEMA,
    [HILL_CLIMBER_SERIES_COLLECTION]: HILL_CLIMBER_SERIES_SCHEMA,
  },
  guide: HILL_CLIMBER_GUIDE,
  constraints: [
    {
      name: "one_climb",
      kind: "max_records",
      collection: HILL_CLIMBER_CLIMBS_COLLECTION,
      max: 1,
      message:
        "This Hill climber already has a target. Create another Hill climber from the template for a new one.",
    },
    {
      name: "some_suggestions",
      kind: "max_records",
      collection: HILL_CLIMBER_SUGGESTIONS_COLLECTION,
      max: 30,
      where: { status: "open" },
      message: "There are already 30 open suggestions. Dismiss some before scanning again.",
    },
    {
      name: "retained_suggestions",
      kind: "max_records",
      collection: HILL_CLIMBER_SUGGESTIONS_COLLECTION,
      max: 100,
      message:
        "Suggestion history is full. Remove old dismissed suggestions before scanning again.",
    },
    {
      name: "hypothesis_climb",
      kind: "reference",
      collection: HILL_CLIMBER_HYPOTHESES_COLLECTION,
      field: "climb_id",
      target: HILL_CLIMBER_CLIMBS_COLLECTION,
      on_delete: "cascade",
      message: "A hypothesis must belong to the climb.",
    },
    {
      name: "task_climb",
      kind: "reference",
      collection: HILL_CLIMBER_TASKS_COLLECTION,
      field: "climb_id",
      target: HILL_CLIMBER_CLIMBS_COLLECTION,
      on_delete: "cascade",
      message: "A task must belong to the climb.",
    },
    {
      name: "series_climb",
      kind: "reference",
      collection: HILL_CLIMBER_SERIES_COLLECTION,
      field: "climb_id",
      target: HILL_CLIMBER_CLIMBS_COLLECTION,
      on_delete: "cascade",
      message: "A metric series must belong to the climb.",
    },
    {
      name: "task_hypothesis",
      kind: "reference",
      collection: HILL_CLIMBER_TASKS_COLLECTION,
      field: "hypothesis_id",
      target: HILL_CLIMBER_HYPOTHESES_COLLECTION,
      on_delete: "unset",
    },
  ],
  actions: [
    {
      name: "scan_sessions",
      description:
        "Suggest targets for this Hill climber from the person's recent sessions: list them with " +
        "sys_session_list (about the last 2 weeks, at most 30, preferring the project of this space's " +
        "session; skip this space's own sessions) and read only a little of each: its title, its journal " +
        "when that is available, else its last few messages with sys_session_get_history. Look for " +
        "recurring pain that has a number attached: latency, test, CI or build time, flakiness, error " +
        "rates, bundle size, cost, resource use, eval or benchmark scores, manual toil. If params.hint is " +
        "set, focus on it. Create up to 5 `suggestions` records with status `open`: a short title naming " +
        "the metric and what is measured, a description of what hurts and why it matters (light Markdown " +
        "is fine), a draft `metric` (name, unit, direction) when it is obvious, and `evidence` (session_id, " +
        "session title, a one-line note). Skip anything matching an existing suggestion (any status) or " +
        "the `climbs` record. Before creating suggestions, delete the oldest dismissed records as needed " +
        "to keep at most 100 total; retain the rest for deduplication. Create no more than the available " +
        "slots under the 30-open and 100-total limits. Otherwise read only: do not change code, start anything, or touch `climbs`. Summary: " +
        "one line per suggestion, or why nothing promising turned up. Read sessions in parallel where you can.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: { hint: text(500) },
      },
    },
    {
      name: "evaluate_climb",
      description:
        "Decide whether this Hill climber's target (its one `climbs` record) can be hill climbed, then " +
        'draft a plan or explain why not, as the guide\'s "Evaluating the target" section says. If ' +
        "params.climb_id is present and does not match the current climb, leave it unchanged, append agent " +
        "feedback that the target changed since this context was written, and report `done` asking the person " +
        "to review the current target and send the context again. If no climb exists, report `failed` with " +
        'the summary "No target picked yet." If climb_id is absent, behave as before. Set stage ' +
        "`evaluating` first using sys_space_records with `if_version` (SDK `ifVersion`); use conditional " +
        "writes for the results too, re-read and re-check climb_id after conflicts before applying changes. " +
        "Investigate read-only: do not change code, deploy, or run experiments against " +
        "shared environments. Write `metric` and `feasibility`; then either set stage `not_feasible` with " +
        "`reasons` and `unblockers`, or write `plan`, replace the agent's `proposed` hypotheses with 3 to 6 " +
        "new ones and set stage `planned`. params.context is extra information from the person: take it " +
        "into account and add a `feedback` entry (kind `agent`) saying what it changed. Summary: the verdict " +
        "in one sentence, plus the plan's summary or the main blocker. Split the investigation across " +
        "subagents when that is faster. Ignore params.request_id; it identifies the request.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: { context: text(4000), request_id: id(100), climb_id: id(100) },
      },
    },
    {
      name: "revise_plan",
      description:
        "The person gave params.feedback on the plan (the page also appends it to the climb's `feedback`). " +
        "If params.climb_id or params.plan_revision is given and does not match the current climb or plan, " +
        "leave the plan unchanged, append agent `feedback` that the plan changed since this feedback was " +
        "written, and report `done` asking the person to review the current plan and send the feedback again. " +
        "Check each supplied binding; if both are missing, behave as before. Apply the revision via " +
        "sys_space_records using `if_version` (SDK `ifVersion`); on conflict re-read and re-check the binding " +
        "before retrying. " +
        "Revise `plan` (increment its revision), and `metric`, `feasibility` and the proposed `hypotheses` " +
        "as needed. Keep stage `planned`, or set `not_feasible` with reasons if the feedback shows it cannot " +
        "be done. Append a `feedback` entry of kind `agent` that says briefly what changed. Do not start " +
        "climbing. Summary: what changed. Ignore params.request_id; it identifies the request.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["feedback"],
        properties: {
          feedback: text(4000),
          request_id: id(100),
          climb_id: id(100),
          plan_revision: { type: "number", minimum: 1 },
        },
      },
    },
    {
      name: "start_climb",
      description:
        "The person said go; params.note is optional. Read the climb and plan: if both params.climb_id and " +
        "params.plan_revision are present and either does not match, do not start; leave the stage planned, " +
        "append agent feedback that the plan changed, and report `done`: 'The plan changed before it was " +
        "approved; review it and press Go again.' If either parameter is missing, behave as before. " +
        "If `owner_space_id` is set and differs from this space, adopt the copy as the guide says. " +
        "Get this session ID with sys_session_get_info; refuse if `owner_session_id` names another. " +
        "Check stage `planned` and the same revision, then set `climbing`, `owner_session_id` to this ID " +
        "and `owner_space_id` to this space via sys_space_records using `if_version` (SDK `ifVersion`); on conflict re-read and " +
        "recheck rather than starting a changed plan. " +
        "Start a child session (sys_session_create) with the space ID, plan and guide. Record it as this " +
        "action's session and report `done` once the loop and first tasks exist. Then, in this " +
        "session and not the loop session, set the hourly stall check with sys_timer_set as the guide's " +
        '"Checking for stalls" section says, so a stalled loop is noticed and restarted. The guide\'s ' +
        '"Running the climb" section describes the loop. The person approved the plan, not every step: ' +
        "anything the plan lists as needing approval, and anything that deploys, touches shared, staging or " +
        "production environments, pushes or merges code, or spends significant compute, needs a " +
        "`needs_approval` task and respond_to_task. A kept change is done only once it " +
        "is reviewed, merged, rolled out and measured where the metric lives, as the guide's \"Shipping a " +
        'win" section says; the loop drives it there and asks the person when it needs them. Run independent hypotheses in ' +
        "parallel through subagents or child sessions whenever you can, as the guide's \"Working in " +
        'parallel" section says. Summary: what the loop does first. Ignore params.request_id.',
      params: {
        type: "object",
        additionalProperties: false,
        properties: {
          note: text(4000),
          request_id: id(100),
          climb_id: id(100),
          plan_revision: { type: "number", minimum: 1 },
        },
      },
    },
    {
      name: "respond_to_task",
      description:
        "If `owner_space_id` is set and differs from this space, adopt as the guide says. Before Go, if stage is " +
        "`new`, `evaluating`, `planned` or `not_feasible` and no `owner_session_id`, the receiving space " +
        "session handles this answer itself; no owner or loop is required. Otherwise compare this session ID " +
        "to owner_session_id and follow the guide's owner and child-loop checks. If refused, do not act or " +
        "cancel timers; if nonempty response.answer_id equals params.answer_id, remove only " +
        "that response using `if_version`; re-read on conflict and leave other responses alone. Then report `done` that " +
        "only the person who started the climb can answer. Otherwise reject if params has asked_at but the task does not, " +
        "or the task has asked_at but params does not; also reject if both asked_at values differ or a supplied " +
        "question digest differs. When both timestamps are absent, require params.question to match the question " +
        "digest in the guide. Leave the task waiting, add nothing to it and report `done`. For pre-start if " +
        "params.answer_id is missing, do not act. Before forwarding or acting, if the task waits without a response, " +
        "write decision, text and answer_id via sys_space_records with `if_version` (SDK `ifVersion`); re-read on " +
        "conflict. Act only if nonempty response.answer_id equals params.answer_id, or after Go a legacy response " +
        "has no answer_id and its decision and text match. Otherwise report `done`: 'That question was already answered.' " +
        "Re-read the climb; if Go set an owner, apply the owner checks and route through the loop. For pre-start " +
        "apply the answer to evaluation or the plan, bump its revision if changed, then move the task on; do not " +
        "start climbing. After Go send the task ID and answer to the loop session with sys_session_send, including " +
        "asked_at, question and answer_id; the loop relays it to the worker; both recheck. Do not " +
        "send directly to the task's session. If sending says it is not this session's child, apply the same ID-only " +
        "cleanup and report. See guide for blocked task.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["task_id", "decision"],
        properties: {
          task_id: id(100),
          asked_at: time,
          question: text(64),
          answer_id: id(100),
          decision: oneOf("approve", "reject", "answer"),
          text: text(4000),
        },
      },
    },
    {
      name: "control_climb",
      description:
        "Change the climb's state. If `owner_space_id` is set and differs from this space, adopt as the guide says " +
        "before handling the command. For an adopted copy, Pause or Stop needs no loop; Resume starts a new " +
        "loop and timer here. Otherwise compare this session ID (sys_session_get_info) to the climb's " +
        "owner_session_id; if a loop exists, verify it is this session's child. If ownership is missing or " +
        "different, or the loop is another session's, you must not start a new loop, carry out the work or " +
        "cancel its timers; report `done` that only " +
        "the person who started the climb can control it from their own space session. " +
        "Only the owner may replace its own ended loop; a send refusal is not proof it ended. If sending " +
        "says the loop is not this session's child, do not change state or cancel timers; report the same " +
        "owner-only message. `pause`: " +
        "tell the local loop, if any, to stop after its current step, then set " +
        "stage `paused`. `resume`: set stage `climbing` and continue the loop (start a new loop session if " +
        "the old one ended); for a `done` climb this means climbing further with the remaining or new " +
        "hypotheses. `stop`: stop the local loop if any, mark open tasks `skipped`, set stage `done`, and write " +
        "`status_note` with the final result (the best result against the baseline, the winning " +
        "changes, and any pull request or rollout still in flight). Pause and stop cancel the stall check's timer (sys_timer_cancel) and clear " +
        '`stall_timer_id`; resume sets it again, as the guide\'s "Checking for stalls" section says. ' +
        "Summary: the new state.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["command"],
        properties: { command: oneOf("pause", "resume", "stop") },
      },
    },
    {
      name: "suggest_hypotheses",
      description:
        "Add 3 to 5 new `hypotheses` to the climb (status `proposed`, source `agent`, `order` after the " +
        "existing ones), based on the plan, the results so far, and the code. Do not repeat existing ones. " +
        "Summary: list them.",
      params: { type: "object", additionalProperties: false, properties: {} },
    },
  ],
};
