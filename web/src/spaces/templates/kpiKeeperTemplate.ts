// KPI keeper template: one space per SLO or KPI. It follows the metric on a schedule, ties each
// change to deploys, feature-flag ramps or traffic shifts, and opens investigations the person
// picks. Its fixed page draws everything from records; the space session does the work through
// the actions. The style and script are plain modern JavaScript and CSS inside template literals:
// keep them free of backticks, template substitutions, and unescaped backslashes.

import type { CreateSpaceRevisionRequest } from "../api/spaceApi";
import {
  checkingForStallsGuide,
  SPACE_CHART_HELPERS,
  SPACE_INTERACTION_HELPERS,
  SPACE_KIT_HELPERS,
  SPACE_QUESTION_HELPERS,
  SPACE_TASK_HELPERS,
  waitingOnPersonGuide,
  workingInParallelGuide,
} from "./templateKit";

export const KPI_KEEPER_WATCHES_COLLECTION = "watches";
export const KPI_KEEPER_SUGGESTIONS_COLLECTION = "suggestions";
export const KPI_KEEPER_CHANGES_COLLECTION = "changes";
export const KPI_KEEPER_TASKS_COLLECTION = "tasks";
export const KPI_KEEPER_SERIES_COLLECTION = "series";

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
const watchId = text(100);

const evidence = (max: number) =>
  list(
    {
      type: "object",
      required: ["title"],
      properties: { session_id: text(100), title: text(300), note: text(1000) },
    },
    max,
  );

// The watched KPI and everything decided about it: the metric, feasibility, plan, conversation.
export const KPI_KEEPER_WATCH_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["title", "stage"],
  properties: {
    title: id(200),
    description: text(4000),
    source: oneOf("suggested", "user"),
    stage: oneOf("new", "evaluating", "planned", "not_feasible", "watching", "paused", "done"),
    evidence: evidence(20),
    metric: {
      type: "object",
      properties: {
        name: text(200),
        unit: text(40),
        direction: oneOf("lower", "higher"),
        target: number,
        tolerance: number,
        how_measured: text(2000),
      },
    },
    feasibility: {
      type: "object",
      properties: {
        verdict: oneOf("feasible", "caveats", "not_feasible"),
        clear_metric: oneOf("yes", "partial", "no"),
        clear_metric_note: text(1000),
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
        revision: { type: "number", minimum: 1 },
        summary: text(2000),
        markdown: text(12000),
        interval_s: { type: "number", minimum: 120, maximum: 1000000 },
        detection: text(2000),
        correlation: text(1000),
        sources: list(text(500), 10),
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
    series_timer_id: id(100),
    stall_timer_id: id(100),
    updated_at: time,
  },
};

// A candidate KPI from scanning the person's sessions.
export const KPI_KEEPER_SUGGESTION_SCHEMA = {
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
    status: oneOf("open", "picked", "dismissed", "saved"),
    updated_at: time,
  },
};

// One detected change in the metric, with candidate causes found in the correlation window.
export const KPI_KEEPER_CHANGE_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["watch_id", "title", "status"],
  properties: {
    watch_id: watchId,
    title: id(300),
    status: oneOf("new", "investigating", "explained", "ignored", "dismissed"),
    detected_at: time,
    value: number,
    previous: number,
    delta: number,
    causes: list(
      {
        type: "object",
        required: ["kind", "title"],
        properties: {
          kind: oneOf("deploy", "flag", "traffic", "other"),
          title: text(300),
          at: time,
          evidence: text(1000),
        },
      },
      10,
    ),
    findings: text(4000),
    proposed_fix: text(2000),
    session_id: text(100),
    updated_at: time,
  },
};

// A work item; approval, input and blocked tasks can wait on the person.
export const KPI_KEEPER_TASK_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["watch_id", "title", "status"],
  properties: {
    watch_id: watchId,
    change_id: text(100),
    title: id(300),
    detail: text(4000),
    kind: oneOf(
      "measure",
      "investigate",
      "analysis",
      "code_change",
      "rollback",
      "flag_change",
      "deploy",
      "other",
    ),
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

// The watched metric's points in order, one series per watch.
export const KPI_KEEPER_SERIES_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["watch_id", "name", "points"],
  properties: {
    watch_id: watchId,
    name: id(200),
    unit: text(40),
    direction: oneOf("lower", "higher"),
    target: number,
    tolerance: number,
    points: list(
      {
        type: "object",
        required: ["value"],
        properties: {
          at: time,
          value: number,
          label: text(200),
          env: text(40),
          note: text(300),
          change_id: text(100),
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
  <h1 class="row" style="gap:6px"><svg width="18" height="18" viewBox="0 0 20 20" aria-hidden="true"><circle cx="10" cy="10" r="8" fill="none" stroke="currentColor" stroke-width="1.8"/><path d="M10 10 L14.5 6.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>KPI keeper</h1>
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
  const COLLS = ["watches", "suggestions", "changes", "tasks", "series"];
  // The space bridge allows 240 requests per rolling minute. First-page polls and the
  // continuation walks below stay near 100 per minute, leaving room for the action-progress
  // watches; the watched KPI itself keeps the fastest poll. A budget test pins these numbers.
  const POLL_INTERVAL_MS = { watches: 3000, changes: 5000, tasks: 5000, series: 15000, suggestions: 15000 };
  const WALK_EVERY_MS = 60000;
  const WALK_STAGGER_MS = 3000;
  // The host limits serialized action params to 8 KiB; leave 128 bytes of headroom.
  const ACTION_PARAMS_BUDGET = 8192 - 128;
  const ACTION_TEXT_FIELDS = { scan_kpis: ["hint", 500], evaluate_watch: ["context", 4000], revise_plan: ["feedback", 4000], start_watch: ["note", 4000], respond_to_task: ["text", 4000], investigate_change: ["question", 1000] };
  const ui = { demo: false, preview: false, confirm: null, open: {} };
  const pagination = (() => {
    ${SPACE_KIT_HELPERS}
    return { watchEveryPage, mergeKnown };
  })();

  ${SPACE_INTERACTION_HELPERS}
  ${SPACE_QUESTION_HELPERS}
  ${SPACE_TASK_HELPERS}
  const chartHelpers = (() => { ${SPACE_CHART_HELPERS} return { niceTicks, metricChartBounds, metricChartReferences }; })();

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
  // The sign of a delta says which way the metric moved; the direction says whether that helps.
  function deltaText(delta, dir, unit) {
    if (!isNum(delta) || delta === 0) return isNum(delta) ? "no change" : "";
    const arrow = delta > 0 ? "▲" : "▼";
    const good = dir === "higher" ? delta > 0 : delta < 0;
    return arrow + " " + fmt(Math.abs(delta), unit) + " " + (good ? "better" : "worse");
  }
  function inlineMd(text, cls) {
    const span = document.createElement("div");
    span.className = cls || "desc";
    span.innerHTML = mdInline(String(text || "").replace(/\\s+/g, " ")); // mdInline escapes first
    return span;
  }
  const byCreated = (a, b) => (a.createdAt || "").localeCompare(b.createdAt || "");

  // ---------- example watch (made-up, in memory only) ----------
  const TICK = String.fromCharCode(96); // a Markdown code mark
  const DEMO_PTS = [1.4, 1.5, 1.3, 1.6, 1.4, 1.2, 1.5, 1.4, 1.3, 2.4, 2.2, 0.9];
  const demoAt = (i) => new Date(Date.now() - (11 - i) * 86400 * 1000 - 3 * 3600 * 1000).toISOString();
  const DEMO = {
    watches: [{ id: "x", value: {
      title: "Checkout error rate (rolling 1 day)", source: "user", stage: "watching",
      description: "Keeps the **checkout error rate** inside its service-level objective. A day outside the band gets tied to deploys, feature-flag ramps or traffic shifts before anyone is paged.",
      metric: { name: "Error rate", unit: "%", direction: "lower", target: 1.5, tolerance: 0.3,
        how_measured: "The daily objective query on the service dashboard: failed checkout requests over a rolling 1-day window, as a share of all checkout requests." },
      feasibility: { verdict: "feasible", clear_metric: "yes", clear_metric_note: "The dashboard query matches the objective's definition.",
        checks: [{ label: "Metric is readable", status: "pass", note: "Daily query through the dashboard connection." }, { label: "Deploy history is readable", status: "pass", note: "Release pipeline history covers the window." }, { label: "Feature-flag history is readable", status: "pass", note: "" }, { label: "Traffic data is readable", status: "warn", note: "Volume is available; the region mix is not, so traffic causes stay coarse." }] },
      plan: { revision: 2, summary: "Watch the daily error rate against the 1.5% objective; investigate any day outside 1.2–1.8%.",
        markdown: "### Each pass\\n- Run the objective query and append the point.\\n- A day outside 1.2–1.8% is a change; confirm it with one repeat reading.\\n- Look 24 hours back for deploys, feature-flag ramps and traffic shifts, and record the candidates with short evidence.\\n\\n### Needs your approval\\n- Rollbacks, feature-flag changes and deploys",
        interval_s: 86400, detection: "A day outside the 1.2–1.8% band, confirmed with one repeat reading.",
        correlation: "The 24 hours before the change: deploys, feature-flag changes, traffic volume and mix.",
        sources: ["Deploy history from the release pipeline", "Feature-flag change history", "Traffic volume by day"] },
      feedback: [{ text: "Ignore seasonal dips unless they last two days.", kind: "feedback", at: "2026-11-25T09:12:00Z" }, { text: "Added that to the detection rule.", kind: "agent", at: "2026-11-25T09:20:00Z" }, { text: "Go", kind: "go", at: "2026-11-25T09:24:00Z" }],
      status_note: "Last pass ran 2 h ago; one change is being investigated.", updated_at: demoAt(11) } }],
    suggestions: [],
    changes: [
      ["r1", "Error rate reached 2.4%, above the 1.8% band edge", "investigating", 2.4, 1.3, 1.1,
        [["deploy", "Checkout service deploy", "Deploy finished 5 hours before the first high reading"], ["traffic", "Holiday traffic surge", "Requests up 60% over the daily average"]],
        "Replaying the deployed build against recorded traffic reproduces the failures; the traffic surge alone does not. The deploy is the leading candidate.", "s-inv", "Roll back while a fix is prepared?"],
      ["r2", "Error rate dipped to 0.9%, below the 1.2% band edge", "explained", 0.9, 1.3, -0.4,
        [["flag", "Retries feature flag ramped to 100%", "The ramp finished the day before the dip"]],
        "The retries feature flag removed most duplicate failures, so the rate fell below the band on its own. No action needed.", "s-inv2", ""],
    ].map(([id, title, status, value, previous, delta, causes, findings, sessionId, fix], i) => ({ id, value: {
      watch_id: "x", title, status, detected_at: demoAt(9 + i), value, previous, delta,
      causes: causes.map(([kind, t, note], j) => ({ kind, title: t, at: demoAt(8 + j), evidence: note })),
      findings, session_id: sessionId, updated_at: demoAt(10 + i), proposed_fix: fix || undefined } })),
    tasks: [
      ["t3", "Roll back the checkout deploy", "rollback", "needs_approval", "r1", { ask: "The investigation points at yesterday's checkout deploy. Roll it back while a fix is prepared?", detail: "The deploy is the strongest candidate cause: the rate rose within 5 hours of it and a replay reproduces the failures." }],
      ["t2", "Pick the next investigation", "investigate", "needs_input", "r1", { ask: "Which change should be investigated next?", options: ["Keep digging into the 2.4% spike", "Explain the 0.9% dip in more depth", "Neither today"] }],
      ["t1", "Run the daily objective query", "measure", "running", null, { detail: "Today's pass is running." }],
      ["t4", "Explain the 0.9% dip", "analysis", "done", "r2", { result: "Explained by the retries feature flag ramp." }],
    ].map(([id, title, kind, status, hid, extra], i) => ({ id, value: Object.assign({ watch_id: "x", title, kind, status, order: i + 1, updated_at: demoAt(11 - i) }, hid ? { change_id: hid } : {}, extra) })),
    series: [
      { id: "s1", value: { watch_id: "x", name: "Error rate", unit: "%", direction: "lower", target: 1.5, tolerance: 0.3,
        points: DEMO_PTS.map((value, i) => ({ at: demoAt(i), value, label: "Daily pass", env: "prod", change_id: i === 9 ? "r1" : i === 11 ? "r2" : undefined })) } },
    ],
  };
  const demo = Object.fromEntries(COLLS.map((n) => [n, new Map((DEMO[n] || []).map((r) => {
    const at = r.value.updated_at || "2026-11-25T09:00:00Z";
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

  function setLocal(name, doc) { markFresh(fresh, name, doc.id, doc); live[name].set(doc.id, doc); if (name === "watches") invalidatePreStartRetries(live.watches); scheduleRender(); }
  function setDeleted(name, id) { markFresh(fresh, name, id, null); live[name].delete(id); if (name === "watches") { retireObservedTarget(id); invalidatePreStartRetries(live.watches); } scheduleRender(); }

  function applySnapshot(name, items, complete) {
    const map = mergeSnapshot(pagination.mergeKnown, live[name], items, complete, fresh, name, Date.now());
    if (name === "watches") { for (const id of map.keys()) retireObservedTarget(id); invalidatePreStartRetries(map); }
    if (name === "tasks") {
      for (const [id, sent] of sentAnswers) {
        const d = map.get(id);
        if (!d || d.value.response || !NEEDS.includes(d.value.status)) sentAnswers.delete(id);
        else if (taskQuestion(d.value) !== sent.question) questionChanged(id, sent.question);
      }
      for (const [key, pending] of unresolvedAnswers) {
        // A bare entry is an operation lock for a non-answer request, not a task answer.
        if (typeof pending !== "object" || pending === null || !pending.taskId) continue;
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
    }, { intervalMs: POLL_INTERVAL_MS[name], limit: 100, walkEveryMs: WALK_EVERY_MS, walkDelayMs: index * WALK_STAGGER_MS });
  });

  const { act, openAction, lastTracked, reconcileUnresolved } = createActionTools({
    client, actions, tracked, recent, busy, unresolved, unresolvedByKey: unresolvedAnswers, unresolvedTargets, unresolvedRequests, errs, scheduleRender,
    isDisabled: () => ui.demo || ui.preview, hideProgress: () => ui.demo, isProtected: (key) => ["eval", "rev", "go"].includes(key), blockedKey: "reset", openStatuses: OPEN,
    isKeyProtected: (key, name) => name === "respond_to_task", retryBlockedReason: preStartRetryBlock,
    retryUnknownMessage: "Retry to check its outcome before discarding this KPI.", retryKeyUnknownMessage: "Retry to check its outcome before answering this task again.",
    recoveredMessage: "The earlier request finished. Review the current plan before continuing.", bindingChangedMessage: "The target or plan changed. Review it before continuing.",
    currentTarget: theWatch, bindingFor: preStartBinding, sameBinding: samePreStartBinding,
    sameTarget: (binding) => { const w = theWatch(); return !!w && w.id === binding.targetId && (w.createdAt || null) === binding.createdAt; },
    invalidateRetries: () => invalidatePreStartRetries(live.watches),
    taskQuestion, getTask: (id) => live.tasks.get(id), questionChanged, answerLock, randomId,
    textFields: ACTION_TEXT_FIELDS, paramsBudget: ACTION_PARAMS_BUDGET,
  });

  function preStartBinding(key, w) {
    return recordBinding(w, key === "eval" ? null : w && w.value.plan ? w.value.plan.revision ?? null : null);
  }
  function samePreStartBinding(key, binding, w) {
    return sameRecordBinding(binding, w, key === "eval" ? null : w && w.value.plan ? w.value.plan.revision ?? null : null);
  }
  function invalidatePreStartRetries(watches) {
    const current = newestWatch(watches);
    for (const key of ["eval", "rev", "go"]) {
      const error = errs.get(key);
      if (!error || !error.binding || samePreStartBinding(key, error.binding, current)) continue;
      if (unresolved.has(key)) errs.set(key, { message: "An earlier request belonged to a different target or plan; check its status.", binding: error.binding });
      else errs.delete(key);
    }
  }
  function preStartRetryBlock(key, binding) {
    const w = theWatch();
    const original = binding || (errs.get(key) && errs.get(key).binding);
    if (original && !samePreStartBinding(key, original, w)) return "This request belongs to a different target or plan.";
    if (w && unresolvedTargets.has(key) && unresolvedTargets.get(key) !== w.id) return "This request belongs to a different target.";
    const allowed = key === "eval" ? ["new", "not_feasible"] : ["planned"];
    const evaluationRecovery = key === "eval" && unresolved.has(key) && w && w.value.stage === "planned";
    if (!w || (!allowed.includes(w.value.stage) && !evaluationRecovery)) return "The watch has moved past this step.";
    const names = { eval: "evaluate_watch", rev: "revise_plan", go: "start_watch" };
    if (["eval", "rev", "go"].some((other) => other !== key && busy.has(other))) return "Another pre-start request is still being sent.";
    if ([...actions.values()].some((a) => OPEN.includes(a.status) && Object.values(names).includes(a.action) && !(unresolved.has(key) && a.action === names[key]))) return "Another pre-start action is still running.";
    return "";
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
      if ((key === "own" || key.startsWith("pick:")) && retireObservedCreate(pending, id)) {
        delete pendingCreates[key];
        errs.delete(key);
      }
    }
  }
  // A retry must reuse the exact request if the earlier create might have landed.
  async function createPending(name, key) {
    return settlePendingCreate(pendingCreates, key, (pending) => {
      const options = { idempotencyKey: pending.id };
      if (name === "watches") options.id = pending.id;
      return cols[name].create(pending.value, options);
    }, msg);
  }
  function targetCreatePending() { return Object.keys(pendingCreates).some((key) => key === "own" || key.startsWith("pick:")); }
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
    new: ["KPI picked", "accent"], evaluating: ["Evaluating", "accent"],
    planned: ["Plan ready", "warn"], not_feasible: ["Not watchable", "crit"], watching: ["Watching", "good"],
    paused: ["Paused", "serious"], done: ["Stopped", ""],
  };
  const stageBadge = (stage) => badge((STAGE[stage] || [stage])[0], (STAGE[stage] || [])[1]);
  const TASK = {
    todo: ["To do", ""], running: ["Running", "accent"], needs_approval: ["Needs approval", "warn"],
    needs_input: ["Needs input", "warn"], blocked: ["Blocked", "serious"], done: ["Done", "good"],
    failed: ["Failed", "crit"], skipped: ["Skipped", ""],
  };
  const CHANGE = {
    new: ["New change", "crit"], investigating: ["Investigating", "warn"], explained: ["Explained", "good"],
    ignored: ["Ignored", ""], dismissed: ["Dismissed", ""],
  };
  const KIND = { deploy: "Deploy", flag: "Feature flag", traffic: "Traffic", other: "Other" };
  const refAttrs = (coll, doc, label) => (ui.demo ? {} : { "data-omnigent-ref": coll + "/" + doc.id, "data-omnigent-label": label });
  function openSessionBtn(sessionId, label) {
    if (!sessionId || ui.demo) return null;
    return h("button", { type: "button", class: "small", onclick: () => client.navigation.openSession(sessionId, { display: "tab" }).catch(() => {}) }, label || "Open session");
  }
  const confirm = (prompt, yesLabel, onYes, disabled) => confirmInline(h, () => { ui.confirm = null; }, scheduleRender, prompt, yesLabel, onYes, disabled);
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
  function newestWatch(watches) {
    let pick = null;
    for (const w of watches.values()) if (!pick || (w.createdAt || "") > (pick.createdAt || "")) pick = w;
    return pick;
  }
  function theWatch() { return newestWatch(store.watches); }
  const mine = (coll, w) => [...store[coll].values()].filter((d) => w && d.value.watch_id === w.id);
  const primaryOf = (w) => mine("series", w)[0] || null;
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
  // A task of an already-triaged change is retired: never waiting, never answerable.
  const changeTriaged = (t) => {
    const ch = t.value.change_id && store.changes.get(t.value.change_id);
    return !!ch && ["ignored", "dismissed"].includes(ch.value.status);
  };
  const waiting = (t) =>
    !changeTriaged(t) && NEEDS.includes(t.value.status) && !t.value.response && !answerOf(t);
  // A change with tasks that still wait cannot be triaged from under them.
  const linkedWaiting = (changeId) =>
    mine("tasks", theWatch()).filter(
      (t) => t.value.change_id === changeId && waiting(t),
    );
  const waitingTasks = (w) => mine("tasks", w).filter(waiting).sort((a, b) => NEEDS.indexOf(a.value.status) - NEEDS.indexOf(b.value.status));
  const { needsPanel, tasksCard } = createTaskCards({ h, ui, busy, drafts, field, respondTask,
    refAttrs: (task, title) => refAttrs("tasks", task, title), badge, TASK, NEEDS, md, errLine,
    getTasks: (w) => mine("tasks", w), getRelated: (t) => t.value.change_id && store.changes.get(t.value.change_id),
    sentAnswers, waiting, rel, openSessionBtn, detailsBox, questionOf: (task) => taskQuestion(task.value), lockFor: answerLock, answerOf,
    isAnswerLocked: (key, question) => { const pending = unresolvedAnswers.get(key); return !!(pending && pending.question === question); },
  });
  function workingAction() {
    const e = openAction("evaluate_watch"); if (e) return [e, "Checking that the metric and its change sources can be read, then drafting a plan…"];
    const r = openAction("revise_plan"); if (r) return [r, "Revising the plan with your feedback…"];
    const s = openAction("start_watch"); if (s) return [s, "Setting up the watch…"];
    return null;
  }
  const planWaiting = (w) => !!w && w.value.stage === "planned" && !workingAction() && !busy.has("go") && !busy.has("rev") && unresolved.size === 0;
  function stats(w) {
    const s = primaryOf(w);
    const metric = (w && w.value.metric) || {};
    const v = s ? s.value : {};
    const dir = v.direction || metric.direction || "lower";
    const unit = v.unit !== undefined ? v.unit : metric.unit;
    const pts = (v.points || []).filter((p) => isNum(p.value));
    const target = isNum(v.target) ? v.target : isNum(metric.target) ? metric.target : null;
    const tolerance = isNum(v.tolerance) ? v.tolerance : isNum(metric.tolerance) ? metric.tolerance : null;
    const latest = pts.length ? pts[pts.length - 1].value : null;
    const previous = pts.length > 1 ? pts[pts.length - 2].value : null;
    let inBand = null;
    if (isNum(latest) && isNum(target)) inBand = !isNum(tolerance) || Math.abs(latest - target) <= tolerance;
    return { series: s, dir, unit, pts, target, tolerance, latest, previous, inBand, name: v.name || metric.name || "Metric" };
  }
  function openChanges(w) {
    return mine("changes", w).filter((ch) => ["new", "investigating"].includes(ch.value.status)).sort(byCreated);
  }
  function settledChanges(w) {
    return mine("changes", w).filter((ch) => ["explained", "ignored", "dismissed"].includes(ch.value.status))
      .sort((a, b) => (b.updatedAt || "").localeCompare(a.updatedAt || ""));
  }

  // ---------- chrome ----------
  function renderConn() {
    const states = COLLS.map((n) => conn[n]);
    const status = document.getElementById("conn");
    if (!status) return;
    status.textContent = states.includes("reconnecting") ? "Reconnecting…" : states.includes("stale") ? "Offline, showing last data" : states.includes("loading") ? "Loading…" : "";
  }
  function renderTop() {
    const w = theWatch();
    document.getElementById("crumb").textContent = w ? w.value.title : "";
    const n = w ? waitingTasks(w).length : 0;
    const plan = planWaiting(w);
    const node = document.getElementById("needs-top");
    if (!n && !plan) { node.replaceChildren(); return; }
    const text = plan && !n ? "⚑ Plan waiting for your go" : "⚑ " + (n + (plan ? 1 : 0)) + " waiting on you";
    node.replaceChildren(h("button", { type: "button", class: "needs-pill", title: "Show what's waiting for your approval or input",
      onclick: () => { const t = document.querySelector(".attn-target"); if (t && t.scrollIntoView) t.scrollIntoView({ behavior: "smooth", block: "start" }); } }, text));
  }
  const scrollPage = (top) => { if (typeof window.scrollTo === "function") window.scrollTo(0, top); };
  function setDemo(on) { ui.demo = on; store = on ? demo : live; ui.confirm = null; scheduleRender(); scrollPage(0); }
  const demoBanner = () => h("div", { class: "notice demo", role: "note" }, h("span", {}, h("strong", {}, "Example watch. "), "Made-up data showing what a running watch looks like. Buttons are off here."),
    h("button", { type: "button", class: "small", onclick: () => setDemo(false) }, "← Back to picking a KPI"));

  function render() {
    const active = document.activeElement;
    const focus = active && active.id ? { id: active.id, s: active.selectionStart, e: active.selectionEnd } : null;
    const main = document.getElementById("main");
    if (!main) return;
    const scrollY = window.scrollY || 0;
    let content;
    if (!ui.demo && !loaded.__first) content = [h("p", { class: "muted" }, h("span", { class: "spinner" }), " Loading…")];
    else {
      const w = theWatch();
      content = [ui.demo ? demoBanner() : null, w ? renderWatch(w) : renderPick()];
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
    const map = { new: 1, evaluating: 1, not_feasible: 1, planned: 2, watching: 3, paused: 3, done: 3 };
    const idx = stage ? (map[stage] === undefined ? 1 : map[stage]) : 0;
    const names = ["KPI", "Workability", "Plan", "Watch"];
    return h("div", { class: "stepper", role: "list" }, names.map((n, i) => {
      let cls = "step", mark = "";
      if (i < idx || (stage === "done" && i === 3)) { cls += " done"; mark = " ✓"; }
      else if (i === idx) { if (stage === "not_feasible") { cls += " failed"; mark = " ✕"; } else cls += " current"; }
      return h("div", { class: cls, role: "listitem", "aria-current": i === idx ? "step" : null }, (i + 1) + " · " + n + mark);
    }));
  }

  // ---------- step 1: pick the KPI ----------
  function renderPick() {
    return [
      h("div", {},
        h("h2", {}, "Which KPI should be watched?"),
        h("p", { class: "sub" }, "This KPI keeper follows one SLO or KPI. Pick it here; the agent checks that the metric and its change sources can be read, plans the watch with you and runs it once you say go. For another KPI later, create another KPI keeper from the template.")),
      stepper(null),
      h("section", { class: "grid2" }, scanCard(), ownCard()),
      errLine("reset"), suggestionsSection(),
      h("p", { class: "muted small-text", style: "margin-top:20px" }, "Not sure what a watch looks like? ",
        h("button", { type: "button", class: "link small-text", onclick: () => setDemo(true) }, "See an example watch")),
    ];
  }
  function scanCard() {
    const open = openAction("scan_kpis");
    const last = lastTracked("scan_kpis");
    const hint = () => (drafts["scan-hint"] || "").trim();
    const go = () => act("scan", "scan_kpis", hint() ? { hint: hint() } : {});
    return h("div", { class: "card stack" },
      h("h3", {}, "Suggest from my recent sessions"),
      h("p", { class: "sub small-text" }, "The agent reads your recent sessions and proposes KPIs with a number attached: error rates, latency, availability, throughput, cost, queue depth, flake rates. It also checks which dashboard, query or metrics connection could serve each one."),
      h("p", { class: "muted small-text" }, "People with access to this space can see the suggestions and the session details they cite."),
      field("scan-hint", { placeholder: "Optional focus, e.g. “checkout availability against its objective”", maxlength: 500, "data-omnigent-requires": "action", onEnter: go }),
      h("div", { class: "row" }, h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: !!open || busy.has("scan"), onclick: go },
        open ? "Scanning…" : busy.has("scan") ? "Requesting…" : store.suggestions.size ? "Scan again" : "Scan recent sessions")),
      errLine("scan"),
      actionStatus(open || last, { open: "Reading your recent sessions…" }));
  }
  function ownCard() {
    return h("div", { class: "card stack" },
      h("h3", {}, "…or name the KPI yourself"),
      h("p", { class: "sub small-text" }, "Say what should be watched and where its number lives. The agent checks whether it and its change sources can be read, then drafts a plan."),
      field("own-title", { placeholder: "e.g. Checkout error rate (rolling 1 day)", maxlength: 200, "data-omnigent-requires": "write", onEnter: () => pick(null) }),
      field("own-desc", { multiline: true, rows: 3, maxlength: 4000, placeholder: "Context (optional): the dashboard or query, the objective or normal band, and where deploys, feature-flag changes and traffic data live", "data-omnigent-requires": "write" }),
      h("div", { class: "row" }, h("button", { type: "button", class: "primary", "data-omnigent-requires": "write", disabled: busy.has("own") || [...busy].some((k) => k.startsWith("pick:")) || targetCreatePending() || suggestionRecoveryBusy(), onclick: () => pick(null) }, busy.has("own") ? "Starting…" : "Watch this KPI")),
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
        if (!title) throw new Error("Name the KPI first.");
        value = { title, stage: "new", source: "user", updated_at: nowIso() };
        const desc = (drafts["own-desc"] || "").trim();
        if (desc) value.description = desc;
      }
      if (!pendingCreates[key]) pendingCreates[key] = { value: JSON.parse(JSON.stringify(value)), id: randomId("pick") };
      value = pendingCreates[key].value;
      const doc = await createPending("watches", key);
      if (!doc) return;
      setLocal("watches", doc);
      if (!sugg) {
        if ((drafts["own-title"] || "").trim() === value.title) drafts["own-title"] = "";
        if ((drafts["own-desc"] || "").trim() === (value.description || "")) drafts["own-desc"] = "";
      }
      // Request right away: the host accepts an action only shortly after the click.
      if (canAct() && !(await act("eval", "evaluate_watch", { watch_id: doc.id }, undefined, undefined, false, undefined, preStartBinding("eval", doc)))) {
        const e = errs.get("eval");
        if (e && e.gate) errs.set("eval", { message: "Click “Check workability” to start." });
      }
      if (sugg) { try { await mutate("suggestions", sugg.id, (v) => { v.status = "picked"; v.updated_at = nowIso(); return v; }); } catch (_) { /* cosmetic */ } }
    });
  }
  function suggestionsSection() {
    const all = [...store.suggestions.values()];
    const open = all.filter((s) => (s.value.status || "open") === "open").sort(byCreated);
    const saved = all.filter((s) => s.value.status === "saved").sort(byCreated);
    const picked = all.filter((s) => s.value.status === "picked").sort(byCreated);
    const dismissed = all.filter((s) => s.value.status === "dismissed").length;
    if (!open.length && !saved.length && !picked.length) return dismissed ? h("p", { class: "muted small-text", style: "margin-top:14px" }, dismissed + " dismissed suggestion" + (dismissed === 1 ? "" : "s") + ". Scan again for more.") : null;
    return [
      h("div", { class: "group-title" }, "Suggestions · " + (open.length + saved.length + picked.length)),
      h("div", { class: "sugg-list" }, open.concat(saved, picked).map(suggestionCard)),
    ];
  }
  async function hasWatch() {
    let cursor = null;
    const seen = new Set();
    for (let pages = 0; pages < 10; pages++) {
      const page = await cols.watches.list(cursor ? { limit: 1, cursor } : { limit: 1 });
      if ((page.items || []).length) return true;
      if (!page.nextCursor) return false;
      if (seen.has(page.nextCursor)) throw new Error("Could not verify whether a watch exists. Try again.");
      seen.add(page.nextCursor); cursor = page.nextCursor;
    }
    throw new Error("Could not verify whether a watch exists. Try again.");
  }
  function suggestionCard(s) {
    const v = s.value, key = "pick:" + s.id, dkey = "dis:" + s.id;
    const picking = busy.has("own") || [...busy].some((k) => k.startsWith("pick:")) || targetCreatePending() || suggestionRecoveryBusy();
    const m = v.metric || {};
    const picked = v.status === "picked";
    return h("div", Object.assign({ class: "card sugg" }, refAttrs("suggestions", s, v.title)),
      h("div", { class: "row" }, picked ? badge("Previously picked", "warn") : v.status === "saved" ? badge("Saved", "accent") : badge("Suggested", "accent")),
      h("div", { class: "t" }, v.title),
      v.description ? inlineMd(v.description) : null,
      m.name ? h("div", { class: "small-text sub" }, "Metric: " + m.name + (m.unit ? " (" + m.unit + ")" : "") + (m.direction ? ", " + m.direction + " is better" : "")) : null,
      (v.evidence || []).slice(0, 3).map((e) => h("div", { class: "row small-text muted", style: "flex-wrap:nowrap" },
        h("span", {}, "↳ " + e.title + (e.note ? ": " + e.note : "")), openSessionBtn(e.session_id, "Open"))),
      h("div", { class: "row actions" },
        h("button", { type: "button", class: picked ? "" : "primary", "data-omnigent-requires": "write", disabled: picking || busy.has(dkey), onclick: () => pick(s) }, busy.has(key) ? "Starting…" : "Watch this"),
        h("button", { type: "button", "data-omnigent-requires": "write", disabled: picking || busy.has(dkey), onclick: () => run(dkey, () => mutate("suggestions", s.id, (x) => { x.status = "dismissed"; x.updated_at = nowIso(); return x; })) }, busy.has(dkey) ? "Dismissing…" : "Dismiss")),
      errLine(key), errLine(dkey));
  }
  function suggestionRecoveryBusy() { return busy.has("reset") || [...busy].some((key) => key.startsWith("offer:")); }

  // ---------- the watch ----------
  function renderWatch(w) {
    const v = w.value;
    const running = ["watching", "paused", "done"].includes(v.stage);
    return [
      h("div", refAttrs("watches", w, v.title),
        h("div", { class: "row" }, stageBadge(v.stage),
          h("span", { class: "muted small-text" }, v.source === "suggested" ? "Suggested from your sessions" : "Your KPI"),
          v.updated_at ? h("span", { class: "muted small-text" }, "· updated " + rel(v.updated_at)) : null),
        h("h2", { style: "margin-top:6px" }, v.title),
        v.description ? md(v.description, "sub") : null),
      stepper(v.stage),
      running ? renderWatching(w) : renderPre(w),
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
    const verdict = { feasible: ["good", "✓", "Workable"], caveats: ["warn", "!", "Workable, with caveats"], not_feasible: ["crit", "✕", "Not workable right now"] }[f.verdict] || ["warn", "?", "Undecided"];
    const iconFor = (s) => h("span", { class: "icon " + s, "aria-hidden": "true" }, s === "pass" ? "✓" : s === "warn" ? "!" : "✕");
    const cm = { yes: "pass", partial: "warn", no: "fail" }[f.clear_metric];
    const body = [
      h("div", { class: "verdict " + verdict[0] }, h("span", { class: "icon " + (verdict[0] === "good" ? "pass" : verdict[0] === "warn" ? "warn" : "fail") }, verdict[1]), verdict[2]),
      f.clear_metric ? h("div", { class: "row" }, iconFor(cm || "warn"), h("div", {}, h("div", { class: "t" }, "Clear metric: " + ({ yes: "yes", partial: "partly", no: "no" }[f.clear_metric])), f.clear_metric_note ? h("div", { class: "sub small-text" }, f.clear_metric_note) : null)) : null,
      (f.checks || []).length ? [h("h4", {}, "What can be read"), h("ul", { class: "checks" }, f.checks.map((ck) => h("li", {}, iconFor(ck.status), h("div", {}, h("div", { class: "t" }, ck.label), ck.note ? h("div", { class: "sub small-text" }, ck.note) : null))))] : null,
      (f.reasons || []).length ? [h("h4", {}, f.verdict === "not_feasible" ? "Why not" : "Notes"), h("ul", { class: "small-text" }, f.reasons.map((r) => h("li", {}, r)))] : null,
      (f.unblockers || []).length ? [h("h4", {}, "What would make it workable"), h("ul", { class: "small-text" }, f.unblockers.map((r) => h("li", {}, r)))] : null,
    ];
    if (collapsed) return detailsBox("feas", "Workability", body);
    return h("div", { class: "card" }, h("h3", {}, "Workability"), body);
  }
  function metricCard(v) {
    const m = v.metric;
    if (!m || !m.name) return null;
    return h("div", { class: "card" }, h("h3", {}, "Metric"),
      h("dl", { class: "kv" },
        h("dt", {}, "Name"), h("dd", {}, m.name + (m.unit ? " (" + m.unit + ")" : "")),
        h("dt", {}, "Goal"), h("dd", {}, m.direction === "higher" ? "Higher is better" : "Lower is better"),
        isNum(m.target) ? [h("dt", {}, "Objective"), h("dd", {}, fmt(m.target, m.unit))] : null,
        isNum(m.tolerance) ? [h("dt", {}, "Normal band"), h("dd", {}, "± " + fmt(m.tolerance, m.unit))] : null,
        m.how_measured ? [h("dt", {}, "Measured by"), h("dd", {}, md(m.how_measured))] : null));
  }
  function planBody(v) {
    const p = v.plan || {};
    return [
      p.summary ? h("p", { class: "t" }, p.summary) : null,
      p.markdown ? md(p.markdown) : null,
      isNum(p.interval_s) ? [h("h4", {}, "Cadence"), h("p", { class: "small-text" }, "Every " + (p.interval_s % 86400 === 0 ? p.interval_s / 86400 + " day" + (p.interval_s === 86400 ? "" : "s") : Math.round(p.interval_s / 60) + " minutes") + ".")] : null,
      p.detection ? [h("h4", {}, "Change detection"), h("p", { class: "small-text" }, p.detection)] : null,
      p.correlation ? [h("h4", {}, "Correlation window"), h("p", { class: "small-text" }, p.correlation)] : null,
      (p.sources || []).length ? [h("h4", {}, "Change sources"), h("ul", { class: "small-text" }, p.sources.map((s) => h("li", {}, s)))] : null,
    ];
  }
  // The action already carries the full answer; fit its saved copy within the guard budget.
  function fitFeedback(value, entry) { fitTextList(value, "feedback", entry, 50, RECORD_BUDGET, "The watch has no room for this note."); }
  function fitResponse(value) { fitTextToBytes(value, value.response, "text", RECORD_BUDGET, "The task has no room to save this answer."); }
  // Runs after the action request went out, so a failure here retries the note only.
  async function addFeedback(w, text, kind, draftId) {
    return saveTextEntry({ text, draftId, drafts, canWrite: client.can("write"), run, key: "fb",
      errorPrefix: "Sent to the agent, but saving the note failed: ", save: () => mutate("watches", w.id, (v) => {
        const last = (v.feedback || []).slice(-1)[0];
        if (last && last.kind === kind && last.text === text && Date.now() - (Date.parse(last.at || "") || 0) < 5 * 60 * 1000) return null;
        v.updated_at = nowIso();
        fitFeedback(v, Object.assign({ text, at: nowIso(), kind }, viewerName() ? { by: viewerName() } : {}));
        return v;
      }) });
  }
  function discardBlocked() {
    return busy.has("reset") || busy.has("eval") || busy.has("rev") || busy.has("go") || unresolved.size > 0 || !!workingAction();
  }
  function changeTargetControl(w) {
    if (ui.confirm === "reset") return confirm("Discard this KPI" + (w.value.plan ? " and its plan" : "") + "?", "Discard", () => resetTarget(w), discardBlocked());
    return h("button", { type: "button", "data-omnigent-requires": "write", disabled: discardBlocked(),
      onclick: () => { ui.confirm = "reset"; scheduleRender(); } }, busy.has("reset") ? "Discarding…" : "Pick a different KPI");
  }
  function resetTarget(w) {
    if (discardBlocked()) return;
    let attempted = false;
    return run("reset", async () => {
      const cur = await cols.watches.get(w.id);
      if (cur) {
        if (!["new", "planned", "not_feasible"].includes(cur.value.stage)) throw new Error("This watch has already started or is being evaluated; it cannot be discarded.");
        attempted = true;
        await cols.watches.delete(w.id, { ifVersion: cur.version });
      } else if (!attempted) throw new Error("This KPI was already deleted.");
      setDeleted("watches", w.id);
      if (await hasWatch()) throw new Error("Another watch exists; its suggestions were left alone.");
      for (const s of [...live.suggestions.values()]) {
        if (s.value.status !== "picked") continue;
        await mutate("suggestions", s.id, (x) => { if (x.status !== "picked") return null; x.status = "saved"; x.updated_at = nowIso(); return x; });
      }
    });
  }
  function renderPre(w) {
    const v = w.value, out = [];
    const working = workingAction();
    const last = lastTracked("evaluate_watch", "revise_plan", "start_watch");
    if (working) out.push(h("div", { class: "card" }, actionStatus(working[0], { open: working[1] })));
    else if (v.stage === "evaluating") out.push(h("div", { class: "card row sub" }, h("span", { class: "spinner" }), "The agent is checking this KPI…"));
    else if (last && last.status !== "done") out.push(h("div", { class: "card" }, actionStatus(last)));
    out.push(errLine("eval"), errLine("rev"), errLine("go"));
    out.push(mine("tasks", w).filter((t) => !waiting(t)).map((t) => [errLine("resp:" + t.id), errLine("resp:" + t.id + ":a")]));
    const needs = waitingTasks(w);
    if (needs.length) out.push(needsPanel(needs));

    if (v.stage === "new" && !working) {
      const ctxId = "ctx-eval";
      const go = () => act("eval", "evaluate_watch", (drafts[ctxId] || "").trim() ? { watch_id: w.id, context: drafts[ctxId].trim() } : { watch_id: w.id }, undefined, undefined, false, undefined, preStartBinding("eval", w));
      out.push(h("div", { class: "card stack attn-soft" },
        h("h3", {}, "Next: check that this can be watched"),
        h("p", { class: "sub small-text" }, "The agent checks that the metric can be read through a connected tool, and that each change source can too: deploy history, feature-flag change history and traffic data. Then it drafts a plan, or explains what is missing."),
        field(ctxId, { multiline: true, rows: 2, placeholder: "Anything it should know? Dashboards, queries, connections (optional)", "data-omnigent-requires": "action" }),
        h("div", { class: "row" },
          h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: busy.has("eval") || busy.has("reset") || unresolved.size > 0, onclick: go }, busy.has("eval") ? "Requesting…" : "Check workability"),
          changeTargetControl(w)),
        errLine("reset")));
    }
    out.push(evidenceCard(v));

    if (v.stage === "planned") {
      const fbId = "fb-plan";
      const busyAny = !!working || busy.has("fb") || busy.has("rev") || busy.has("go") || busy.has("reset") || unresolved.size > 0;
      const revise = async () => {
        const text = (drafts[fbId] || "").trim();
        if (!text) { errs.set("rev", { message: "Write some feedback first, or press Go." }); scheduleRender(); return; }
        const params = { feedback: text, watch_id: w.id };
        if (v.plan && isNum(v.plan.revision)) params.plan_revision = v.plan.revision;
        await act("rev", "revise_plan", params, undefined, () => addFeedback(w, text, "feedback", fbId), false, undefined, preStartBinding("rev", w));
      };
      const go = async () => {
        const text = (drafts[fbId] || "").trim();
        const params = { watch_id: w.id };
        if (v.plan && isNum(v.plan.revision)) params.plan_revision = v.plan.revision;
        if (text) params.note = text;
        await act("go", "start_watch", params, undefined, () => addFeedback(w, text || "Go", "go", fbId), false, undefined, preStartBinding("go", w));
      };
      out.push(h("div", { class: "card" + (working ? "" : " attn-soft attn-target") },
        h("div", { class: "row", style: "justify-content:space-between" }, h("h3", {}, "Plan" + (v.plan && v.plan.revision ? " · revision " + v.plan.revision : "")), working || unresolved.size ? null : badge("Waiting for your go", "warn")),
        planBody(v),
        h("h4", {}, "Your call"),
        field(fbId, { multiline: true, rows: 3, placeholder: "Feedback on the plan: cadence, band, correlation window, change sources… (or leave empty and press Go)", "data-omnigent-requires": "action" }),
        h("div", { class: "row", style: "margin-top:8px" },
          h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: busyAny, onclick: go }, busy.has("go") ? "Starting…" : "Go: start watching"),
          h("button", { type: "button", "data-omnigent-requires": "action", disabled: busyAny, onclick: revise }, busy.has("rev") ? "Sending…" : "Revise plan with feedback"),
          changeTargetControl(w)),
        errLine("fb"), errLine("reset")));
    }
    out.push(conversationCard(h, ui.open, scheduleRender, rel, w.id, w.value.feedback, false));
    out.push(h("div", { class: "grid2" }, feasibilityCard(v), metricCard(v)));
    if (v.stage === "not_feasible") {
      const ctxId = "ctx-reeval";
      const reeval = async () => {
        const text = (drafts[ctxId] || "").trim();
        await act("eval", "evaluate_watch", text ? { watch_id: w.id, context: text } : { watch_id: w.id }, undefined, () => text ? addFeedback(w, text, "context", ctxId) : null, false, undefined, preStartBinding("eval", w));
      };
      out.push(h("div", { class: "card stack", style: "margin-top:14px" },
        h("h3", {}, "Think it can be watched?"),
        h("p", { class: "sub small-text" }, "Add what the agent missed, such as a dashboard, a query, or where deploy and feature-flag history live, and it checks again. Or pick a different KPI for this KPI keeper."),
        field(ctxId, { multiline: true, rows: 2, placeholder: "e.g. The objective query lives on the service dashboard; deploy history is on the release page", "data-omnigent-requires": "action" }),
        h("div", { class: "row" },
          h("button", { type: "button", "data-omnigent-requires": "action", disabled: !!working || busy.has("eval") || busy.has("reset") || unresolved.size > 0, onclick: reeval }, "Check again"),
          changeTargetControl(w)),
        errLine("fb"), errLine("reset")));
    }
    return out;
  }

  // ----- watching view -----
  function renderWatching(w) {
    const v = w.value, out = [];
    const ctl = openAction("control_watch");
    const start = openAction("start_watch");
    const measure = openAction("measure_now");
    const control = (command) => act("ctl", "control_watch", { command });
    const ctlBusy = !!ctl || busy.has("ctl");
    const copied = !!v.owner_space_id && v.owner_space_id !== client.context.app.id;
    const buttons = [];
    if (v.stage === "watching") buttons.push(h("button", { type: "button", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => control("pause") }, "Pause"));
    if (v.stage === "paused" || (copied && v.stage === "watching")) buttons.push(h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => control("resume") }, "Resume"));
    if (v.stage !== "done") buttons.push(ui.confirm === "stop"
      ? confirm("Stop the watch and wrap up?", "Stop", () => control("stop"), ctlBusy)
      : h("button", { type: "button", class: "danger", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => { ui.confirm = "stop"; scheduleRender(); } }, "Stop"));
    if (v.stage === "done") buttons.push(h("button", { type: "button", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => control("resume") }, "Watch again"));
    if (v.stage === "watching" && !copied) buttons.push(h("button", { type: "button", "data-omnigent-requires": "action", disabled: ctlBusy || !!measure || busy.has("measure"), onclick: () => act("measure", "measure_now", {}) }, "Measure now"));
    out.push(h("div", { class: "row", style: "margin-bottom:12px" }, buttons,
      ctl || start || measure ? actionStatus(ctl || start || measure, { open: ctl ? "Updating the watch…" : start ? "Setting up the watch…" : "Running one pass now…" }) : null,
      v.status_note ? h("span", { class: "sub small-text" }, v.status_note) : null));
    out.push(errLine("ctl"), errLine("measure"), errLine("fb"), errLine("eval"), errLine("rev"), errLine("go"));
    if (copied) out.push(h("div", { class: "notice" }, "Copied from another space. Resume continues the watch here."));
    out.push(mine("tasks", w).filter((t) => !waiting(t)).map((t) => errLine("resp:" + t.id + ":a")));
    if (v.stage === "done") out.push(h("div", { class: "notice" }, "This watch is stopped. “Watch again” continues it; for a different KPI, create another KPI keeper from the template."));

    const needs = waitingTasks(w);
    if (needs.length) out.push(needsPanel(needs));

    const st = stats(w);
    out.push(tiles(st, w));
    out.push(chartCard(st, w));

    out.push(changesCard(w));
    out.push(h("div", { class: "grid2" }, tasksCard(w), metricCard(v) || h("div", {})));
    out.push(conversationCard(h, ui.open, scheduleRender, rel, w.id, v.feedback, true));
    out.push(h("div", { style: (v.feedback || []).length ? "" : "margin-top:14px" },
      detailsBox("plan", "Plan" + (v.plan && v.plan.revision ? " · revision " + v.plan.revision : ""), [planBody(v)]),
      feasibilityCard(v, true), evidenceCard(v)));
    return out;
  }
  function tiles(st, w) {
    const open = openChanges(w).length;
    const latestPoint = st.pts[st.pts.length - 1];
    const tile = (label, value, note, extra) => h("div", { class: "tile" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value), note ? h("div", { class: "note" }, note) : null, extra || null);
    const delta = isNum(st.latest) && isNum(st.previous) ? st.latest - st.previous : null;
    return h("div", { class: "tiles" },
      tile("Latest " + st.name, fmt(st.latest, st.unit),
        st.pts.length ? "Pass of " + when(latestPoint && latestPoint.at) : "No passes yet",
        isNum(delta) && delta !== 0 ? h("div", { class: "small-text", style: "color:" + ((st.dir === "higher" ? delta > 0 : delta < 0) ? "var(--good-ink)" : "var(--crit-ink)") }, deltaText(delta, st.dir, st.unit)) : null),
      tile("Objective", fmt(st.target, st.unit),
        isNum(st.tolerance) ? "Normal band ± " + fmt(st.tolerance, st.unit) : (st.dir === "higher" ? "Higher" : "Lower") + " is better"),
      tile("Passes", st.pts.length + " points", isNum(st.latest) && st.inBand === false ? "Latest is outside the band" : null),
      tile("Open changes", String(open), open ? "New or being investigated" : "Nothing unexplained"));
  }
  function chartCard(st, w) {
    const s = st.series;
    if (!s) return h("div", { class: "card" }, h("h3", {}, "Trend"), h("p", { class: "muted" }, "No passes yet. The first scheduled reading shows up here."));
    const tableKey = "table-" + s.id;
    const head = h("div", { class: "row", style: "justify-content:space-between;margin-bottom:4px" },
      h("h3", { style: "margin:0" }, st.name + " over passes"),
      h("div", { class: "row" },
        h("span", { class: "sub small-text" }, "Latest " + fmt(st.latest, st.unit)),
        h("button", { type: "button", class: "small", "aria-pressed": ui.open[tableKey] ? "true" : "false", onclick: () => { ui.open[tableKey] = !ui.open[tableKey]; scheduleRender(); } }, ui.open[tableKey] ? "Chart" : "Table")));
    if (!st.pts.length) return h("div", Object.assign({ class: "card" }, refAttrs("series", s, st.name || "metric")), head, h("p", { class: "muted" }, "No passes yet."));
    const bandEdge = isNum(st.target) && isNum(st.tolerance) ? (st.dir === "higher" ? st.target - st.tolerance : st.target + st.tolerance) : null;
    let body;
    if (ui.open[tableKey]) body = pointsTable(st, w);
    else {
      body = [
        // Labels match the kit reference lines' own labels ("Target", "Threshold").
        h("div", { class: "legend", "aria-hidden": "true" },
          h("span", {}, swatchDot(false), "Pass"),
          isNum(st.target) ? h("span", {}, swatchLine("var(--ref)", "1 3"), "Target (objective)") : null,
          isNum(bandEdge) ? h("span", {}, swatchLine("var(--ref)", "1 3"), "Threshold (band edge)") : null),
        h("div", { class: "chart-box", "data-chart": s.id, role: "img",
          "aria-label": st.name + ": " + st.pts.length + " passes, latest " + fmt(st.latest, st.unit) + (isNum(st.target) ? ", objective " + fmt(st.target, st.unit) : "") }),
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
  function pointsTable(st, w) {
    const rows = st.pts.map((p, i) => {
      const ch = p.change_id && store.changes.get(p.change_id);
      return h("tr", {}, h("td", {}, "#" + (i + 1)), h("td", {}, when(p.at)), h("td", {}, fmt(p.value, st.unit)),
        h("td", {}, p.label || (ch ? ch.value.title : "")), h("td", {}, p.env || ""), h("td", {}, p.note || ""));
    });
    return h("div", { style: "max-height:320px;overflow:auto" }, h("table", { class: "data" },
      h("thead", {}, h("tr", {}, ["Pass", "When", "Value", "Label", "Env", "Note"].map((x) => h("th", {}, x)))), h("tbody", {}, rows)));
  }
  function drawCharts() {
    for (const box of document.querySelectorAll("[data-chart]")) drawChart(box);
  }
  function drawChart(box) {
    const s = store.series.get(box.dataset.chart);
    if (!s) return;
    const st = stats(theWatch());
    const pts = st.pts;
    const W = Math.max(280, box.clientWidth || 600), H = 250;
    const m = { l: 56, r: 74, t: 12, b: 26 };
    const pw = W - m.l - m.r, ph = H - m.t - m.b;
    const target = st.target;
    const bandEdge = isNum(target) && isNum(st.tolerance) ? (st.dir === "higher" ? target - st.tolerance : target + st.tolerance) : null;
    const vals = pts.map((p) => p.value).concat([target, bandEdge].filter(isNum));
    const { lo, hi, scale } = chartHelpers.metricChartBounds(vals);
    const ticks = chartHelpers.niceTicks(lo, hi, 5).filter((t) => t >= lo && t <= hi && isNum(t * scale));
    const x = (i) => (pts.length <= 1 ? m.l + pw / 2 : m.l + (i * pw) / (pts.length - 1));
    const yScaled = (val) => m.t + ((hi - val) / (hi - lo)) * ph;
    const y = (val) => yScaled(val / scale);
    let svg = '<svg width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + " " + H + '">';
    for (const t of ticks) {
      svg += '<line x1="' + m.l + '" x2="' + (W - m.r) + '" y1="' + yScaled(t) + '" y2="' + yScaled(t) + '" stroke="var(--grid)" stroke-width="1"/>';
      svg += '<text x="' + (m.l - 8) + '" y="' + (yScaled(t) + 4) + '" text-anchor="end" font-size="11" fill="var(--text-2)">' + esc(fmt(t * scale)) + "</text>";
    }
    svg += '<line x1="' + m.l + '" x2="' + (W - m.r) + '" y1="' + (H - m.b) + '" y2="' + (H - m.b) + '" stroke="var(--border)" stroke-width="1"/>';
    const refs = chartHelpers.metricChartReferences({ target: target, threshold: bandEdge });
    const ly = refs.map((r) => y(r.v));
    if (ly.length === 2 && Math.abs(ly[0] - ly[1]) < 26) { const mid = (ly[0] + ly[1]) / 2; const up = ly[0] <= ly[1] ? 0 : 1; ly[up] = mid - 13; ly[1 - up] = mid + 13; }
    refs.forEach((r, i) => {
      svg += '<line x1="' + m.l + '" x2="' + (W - m.r) + '" y1="' + y(r.v) + '" y2="' + y(r.v) + '" stroke="var(--ref)" stroke-width="1.5" stroke-dasharray="' + r.dash + '"/>';
      svg += '<text x="' + (W - m.r + 6) + '" y="' + (ly[i] - 1) + '" font-size="11" fill="var(--text-2)">' + r.label + "</text>";
      svg += '<text x="' + (W - m.r + 6) + '" y="' + (ly[i] + 11) + '" font-size="11" fill="var(--muted)">' + esc(fmt(r.v, st.unit)) + "</text>";
    });
    const path = pts.map((p, i) => (i ? "L" : "M") + x(i) + " " + y(p.value)).join("");
    svg += pts.length === 1
      ? '<line x1="' + (x(0) - 6) + '" x2="' + (x(0) + 6) + '" y1="' + y(pts[0].value) + '" y2="' + y(pts[0].value) + '" stroke="var(--series-1)" stroke-width="2"/>'
      : '<path d="' + path + '" fill="none" stroke="var(--series-1)" stroke-width="2" stroke-linejoin="round"/>';
    pts.forEach((p, i) => {
      svg += '<circle cx="' + x(i) + '" cy="' + y(p.value) + '" r="4" fill="var(--surface)" stroke="var(--muted)" stroke-width="1.5"/>';
    });
    const labelIdx = pts.length <= 1 ? [0] : [0, Math.round((pts.length - 1) / 2), pts.length - 1];
    if (pts.length > 8) labelIdx.push(Math.round((pts.length - 1) / 4), Math.round(((pts.length - 1) * 3) / 4));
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
      const ch = p.change_id && store.changes.get(p.change_id);
      tip.replaceChildren(
        h("div", { class: "muted" }, "Pass #" + (i + 1) + (p.at ? " · " + when(p.at) : "") + (p.env ? " · " + p.env : "")),
        h("div", { class: "tv" }, fmt(p.value, st.unit)),
        isNum(target) ? h("div", { class: "sub" }, "Objective " + fmt(target, st.unit)) : null,
        ch ? h("div", { style: "margin-top:4px" }, ch.value.title) : p.label ? h("div", { style: "margin-top:4px" }, p.label) : null,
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

  function investigationBusy(changeId) {
    const pending = [...actions.values()].some(
      (a) => OPEN.includes(a.status) && a.action === "investigate_change" && (a.params || {}).change_id === changeId,
    );
    return busy.has("inv:" + changeId) || pending;
  }
  // Re-reads the change's linked tasks from storage: the cached task snapshot can lag
  // a question the loop just created, and the dismissal must not hide it.
  async function storedWaitingLinked(changeId) {
    let cursor;
    const waiting = [];
    for (let pages = 0; pages < 10; pages++) {
      const page = await cols.tasks.list(cursor ? { limit: 100, cursor } : { limit: 100 });
      for (const doc of page.items || []) {
        const t = doc.value || {};
        if (t.change_id !== changeId || !NEEDS.includes(t.status) || t.response) continue;
        const sent = sentAnswers.get(doc.id);
        if (sent && sent.question === taskQuestion(t)) continue;
        waiting.push(doc);
      }
      if (!page.nextCursor) break;
      cursor = page.nextCursor;
    }
    return waiting;
  }
  // Every triage precondition, re-checked inside each mutation attempt so a Retry
  // cannot bypass what the buttons check.
  function triageBlockReason(changeId) {
    const ch = store.changes.get(changeId);
    if (!ch || ch.value.status !== "new") return "This change was already triaged.";
    if (linkedWaiting(changeId).length > 0) return "Answer or reject its open task first.";
    if (investigationBusy(changeId) || triageAnswerBusy(changeId)) return "An action for this change is still in flight.";
    return null;
  }
  // Runs inside each triage attempt, right before the conditional write.
  async function assertTriageable(changeId) {
    const reason = triageBlockReason(changeId);
    if (reason) throw new Error(reason);
    if ((await storedWaitingLinked(changeId)).length > 0) throw new Error("Answer or reject its open task first.");
  }
  // The person may have just answered one of the change's triage tasks; wait for that
  // answer to settle instead of triaging from the page under it.
  function triageAnswerBusy(changeId) {
    const tasks = mine("tasks", theWatch()).filter((t) => t.value.change_id === changeId);
    const answering = [...actions.values()].some(
      (a) => OPEN.includes(a.status) && a.action === "respond_to_task" && tasks.some((t) => t.id === (a.params || {}).task_id),
    );
    if (answering) return true;
    for (const t of tasks) {
      const q = taskQuestion(t.value);
      if (busy.has(answerLock("resp:" + t.id + ":a", q)) || busy.has(answerLock("resp:" + t.id + ":save", q))) return true;
    }
    for (const pending of unresolvedAnswers.values()) {
      if (pending && typeof pending === "object" && pending.taskId && tasks.some((t) => t.id === pending.taskId)) return true;
    }
    return false;
  }
  function changesCard(w) {
    const open = openChanges(w);
    const settled = settledChanges(w);
    const st = stats(w);
    if (!open.length && !settled.length) {
      return h("div", { class: "card" }, h("h3", {}, "Changes"),
        h("p", { class: "muted small-text" }, "No changes detected. Each pass checks the latest reading against the plan's detection rule and records anything outside it here."));
    }
    const row = (ch) => {
      const v = ch.value;
      const delta = deltaText(v.delta, st.dir, st.unit);
      const investigating = v.status === "investigating";
      return h("div", Object.assign({ class: "item" }, refAttrs("changes", ch, v.title)),
        h("div", { class: "row" }, badge((CHANGE[v.status] || [v.status, ""])[0], (CHANGE[v.status] || [])[1]),
          h("span", { class: "t" }, v.title),
          h("span", { class: "muted small-text", style: "margin-left:auto" }, "detected " + rel(v.detected_at || ch.updatedAt))),
        h("div", { class: "small-text sub", style: "margin-top:2px;font-variant-numeric:tabular-nums" },
          (isNum(v.previous) ? fmt(v.previous, st.unit || "") : "?") + " → " + fmt(v.value, st.unit) + (delta ? " (" + delta + ")" : "")),
        (v.causes || []).length ? h("div", { style: "margin-top:4px" },
          (v.causes || []).slice(0, 10).map((c) => h("div", { class: "row small-text", style: "flex-wrap:nowrap" },
            h("span", { class: "badge" }, KIND[c.kind] || c.kind || "Other"),
            h("span", {}, c.title + (c.evidence ? ": " + c.evidence : ""))))) : null,
        investigating ? h("div", { class: "row small-text sub", style: "margin-top:4px" }, h("span", { class: "spinner" }), "An investigation session is running.") : null,
        v.findings ? h("div", { style: "margin-top:4px" }, inlineMd(v.findings, "small-text")) : null,
        v.proposed_fix ? h("div", { class: "small-text", style: "margin-top:2px" }, "Proposed next step: " + v.proposed_fix) : null,
        v.session_id ? h("div", { style: "margin-top:4px" }, openSessionBtn(v.session_id, "Open investigation")) : null,
        // Only an untriaged change shows triage controls; an investigating one is answered
        // through its task, so a running worker is not contradicted from the page.
        v.status === "new" ? h("div", { class: "row", style: "margin-top:6px" },
          h("button", { type: "button", class: "primary small", "data-omnigent-requires": "action", disabled: !!triageBlockReason(ch.id) || busy.has("chg:" + ch.id) || w.value.stage !== "watching" || (!!w.value.owner_space_id && w.value.owner_space_id !== client.context.app.id), title: triageBlockReason(ch.id) || "", onclick: () => investigate(ch) }, investigationBusy(ch.id) || busy.has("inv:" + ch.id) ? "Starting…" : "Investigate"),
          h("button", { type: "button", class: "small", "data-omnigent-requires": "write", disabled: !!triageBlockReason(ch.id) || busy.has("chg:" + ch.id), title: triageBlockReason(ch.id) || "", onclick: () => run("chg:" + ch.id, async () => { await assertTriageable(ch.id); await mutate("changes", ch.id, (x) => { if (x.status !== "new") return null; const reason = triageBlockReason(ch.id); if (reason) throw new Error(reason); x.status = "ignored"; x.updated_at = nowIso(); return x; }); }) }, busy.has("chg:" + ch.id) ? "Saving…" : "Ignore"),
          h("button", { type: "button", class: "small", "data-omnigent-requires": "write", disabled: !!triageBlockReason(ch.id) || busy.has("chg:" + ch.id), title: triageBlockReason(ch.id) || "", onclick: () => run("chg:" + ch.id, async () => { await assertTriageable(ch.id); await mutate("changes", ch.id, (x) => { if (x.status !== "new") return null; const reason = triageBlockReason(ch.id); if (reason) throw new Error(reason); x.status = "dismissed"; x.updated_at = nowIso(); return x; }); }) }, "Dismiss"),
          linkedWaiting(ch.id).length ? h("span", { class: "small-text sub", title: "Answer or reject its open task first" }, "Answer or reject its " + (linkedWaiting(ch.id).length === 1 ? "open task" : linkedWaiting(ch.id).length + " open tasks") + " first.") : null,
          (w.value.stage !== "watching" || (w.value.owner_space_id && w.value.owner_space_id !== client.context.app.id)) ? h("span", { class: "small-text sub", title: "Resume the watch to investigate" }, "Resume the watch to investigate.") : null) : null,
        errLine("inv:" + ch.id), errLine("chg:" + ch.id), errLine("chg:" + ch.id + ":d"));
    };
    return h("div", { class: "card" },
      h("h3", {}, "Changes"),
      h("p", { class: "muted small-text" }, "Each detected change carries its size and direction, the candidate causes found in the correlation window, and what the investigation found."),
      open.map(row),
      settled.length ? detailsBox("settled-changes", "Settled (" + settled.length + ")", settled.map(row), "") : null);
  }
  function investigate(ch) {
    if (ch.value.status !== "new") return;
    const key = "inv:" + ch.id;
    return act(key, "investigate_change", { change_id: ch.id }, undefined, undefined, false, undefined, undefined);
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
    if (changeTriaged(t)) {
      errs.set("resp:" + t.id, { message: "This change was already triaged; its question is closed." });
      scheduleRender();
      return;
    }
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
          return applyFirstAnswer(v, doc, question, response, {
            adopt: (current) => adoptAnswer(t, question, response, current), questionOf: taskQuestion,
            questionChanged: (current) => questionChanged(t.id, question, current), now: nowIso,
            fit: (value) => { fitResponse(value); shortened = value.response.text !== response.text; },
          });
        });
        if (shortened) { errs.set(key, { question, message: "The full answer was sent, but its saved copy was shortened to fit." }); scheduleRender(); }
      }, "Sent to the agent, but saving your answer here failed: ", answerLock(key + ":save", question), question);
    }, false, question);
  }

  setInterval(scheduleRender, 60000); // keep "x minutes ago" fresh
  scheduleRender();
})();
`;

export const KPI_KEEPER_HTML = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="omnigent-template" content="kpi-keeper">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>KPI keeper</title>
<style>${PAGE_STYLE}</style>
</head>
<body>
${PAGE_BODY}
<script>${PAGE_SCRIPT}</script>
</body>
</html>
`;

export const KPI_KEEPER_GUIDE = [
  "# KPI keeper",
  "",
  "One SLO or KPI per KPI keeper. It follows the metric on a schedule, ties each change to deploys, feature-flag ramps or traffic shifts, and opens the investigations the person picks. Use another keeper for a different KPI.",
  "",
  "## Single-owner watch",
  "",
  "Before Go, while stage is `new`, `evaluating`, `planned` or `not_feasible` and no owner is recorded, the receiving space session handles answers without an owner or loop. `start_watch` conditionally sets `watching`, `owner_session_id` and `owner_space_id`. Once `owner_session_id` is set, only that session can control the watch, run passes or answer tasks. Check `sys_session_get_info` and ownership; if missing or different, or the loop belongs to another session, refuse without starting a loop, doing its work or cancelling timers. Only the owner may replace its own ended loop.",
  "",
  "This is agent-side guidance, not server-enforced: another editor's page records their answer briefly, and a page write after cleanup can remain. On refusal, remove a response only if its nonempty `response.answer_id` equals `params.answer_id`; use sys_space_records with `if_version`, re-read on conflict, and leave other responses alone. Report `done` that only the person who started the watch can answer from their own space session.",
  "",
  "If `owner_space_id` is set and differs from this space's ID, this watch was copied. Before handling an action, adopt it: never message the source loop; clear `series_timer_id` and `stall_timer_id` without calling sys_timer_cancel (they belong to the source). First repair copied tasks with `if_version`: clear their source `session_id`; move `running` tasks to `todo` with a note; a task whose worker belongs to the source becomes `blocked` with options to drive it here or leave it there. Conditionally set `owner_session_id` and `owner_space_id` to this session and space using `if_version`; if the stage was `watching`, set `paused` with agent `feedback` and a `status_note` that it was copied and Resume continues here. Re-read on conflict; if another session claimed it, stop. In the same space, a non-owner must still refuse. Resume starts this space's loop and timers; Pause or Stop need no source loop. For an answer without a local loop, the owner starts a paused loop and relays it without resuming work.",
  "",
  "## Flow",
  "",
  "1. No `watches` record yet: the page asks which KPI to watch. `scan_kpis` fills `suggestions`; the person picks one or names their own KPI. The page creates the single `watches` record (stage `new`) and requests `evaluate_watch`.",
  "2. `evaluate_watch`: stage `evaluating`, then `planned` or `not_feasible`.",
  "3. `planned`: the person sends feedback (`revise_plan`) or says go (`start_watch`).",
  "4. `watching`, `paused` and `done`, via `control_watch`. Each pass appends a point and detects changes; `measure_now` runs one pass now.",
  "",
  'Before go, the person can discard the KPI ("Pick a different KPI"). The page deletes the `watches` record, which deletes its changes, tasks and series, and sets the picked suggestion back to `saved`.',
  "",
  'A delayed `evaluate_watch` or `revise_plan` must not pull a running watch back into planning: after the ID and revision checks, re-read the stage and require a pre-start stage (`new`, `evaluating`, `planned` or `not_feasible`); otherwise change nothing and report `done`: "It is already running; pause or stop it first." Re-check the stage after any conditional-write conflict before retrying.',
  "",
  "## Evaluating the KPI",
  "",
  "Judge, investigating read-only (dashboards, queries, docs, the evidence sessions):",
  "",
  "1. Metric: one number with a direction, a definition or query, and a place it lives. Fill `metric`: name, unit, direction, `target` (the objective or band middle), `tolerance` (half the band), how_measured (the query or dashboard panel and its window).",
  "2. Readability: the metric must be readable through a connected tool (SQL, dashboard or metrics MCP servers). Fill `feasibility.checks` with one check per source — the metric, deploy history, feature-flag history and traffic data (pass, warn or fail, with notes). Note every unavailable source rather than assuming it exists.",
  "3. Detection and correlation: how a change is told from noise (outside the band, or SLO burn), and how far back causes are looked for (the correlation window, for example 24 hours).",
  "",
  "Write `feasibility`: verdict, clear_metric and the checks. Without a readable metric, set stage `not_feasible`, fill `reasons` and `unblockers`, and ask the person; do not invent a baseline or a source. Otherwise write `plan`: one-sentence summary; markdown with the metric definition, the pass procedure, the approval list; `interval_s` (default 86400 for a daily cadence; the server refuses intervals under 120 seconds — report that instead of pretending a schedule exists); `detection` (the change rule); `correlation` (the window); `sources` (the readable change sources); and revision (1 or previous + 1). Set stage `planned`.",
  "",
  "",
  "## Collections",
  "",
  "- `watches`: at most one record (rule `one_watch`); this is the watch. `metric`, `feasibility` and `plan` as above; `feedback` (kinds feedback, go and context from the person, agent from you; keep at most 50, trimming or shortening as needed to fit the whole serialized UTF-8 record within 26,624 bytes, leaving room in the 30,720-byte rule guard), `evidence` (sessions that motivated it), `status_note` (a one-line live status), `owner_session_id` and `owner_space_id`, `series_timer_id` (the pass timer) and `stall_timer_id` (the stall check's timer).",
  "- `suggestions`: candidate KPIs from `scan_kpis`. Set `status` explicitly: `open`, `picked`, `dismissed`, or `saved` (restored; does not count as open). At most 30 open and 100 total; delete the oldest dismissed before scanning, retaining the rest for deduplication.",
  "- `changes`: one record per detected change (never a second for a shift an open or `investigating` record already covers). Required fields: `watch_id`, `title`, `status`, `detected_at` (when), `value` and `previous` with `delta` (size and direction; the sign gives it), `causes` (at most 10 candidates found in the correlation window: kind `deploy`, `flag`, `traffic` or `other`, title, when, and short evidence), `findings`, `proposed_fix`, `session_id` (the investigation session), `updated_at`. `status` is `new` until triaged, `investigating` while a worker runs, then `explained`; `ignored` and `dismissed` are set only by the person's answer or the page's buttons. The page refuses triage while it can see an open question, re-reading the linked tasks from storage right before writing; a question that races with a dismissal is retired with a reason, never left waiting invisibly. The page hides such a task once the change is triaged, and answering it does no work.",
  "- `tasks`: concrete work items. Status todo, running, needs_approval, needs_input, blocked, done, failed or skipped. A `needs_input` task with options such as investigate, a known cause, or ignore is how the person triages. Link one to its change with `change_id`, and set `session_id` to the session doing the work.",
  "- `series`: exactly one per watch. `points` are the passes in order: `{at, value, label, env, note, change_id}`, where `env` says where the reading came from and `change_id` links a point to its change.",
  "",
  "In `changes`, `tasks` and `series`, `watch_id` is always the ID of the one `watches` record.",
  "",
  ...waitingOnPersonGuide({
    additionalWaitingClause: '; a `planned` watch shows "Plan waiting for your go"',
    afterQuestionCheck: "After Go, the loop and worker repeat this check before acting. ",
    preStartAnswer:
      "For a pre-start answer, require the matching `answer_id`, apply it directly to evaluation or the plan (bump the plan revision if changed), and move the task on without a loop. Re-read the watch before acting; if Go set an owner, follow the owner and loop rules. ",
    legacyAnswerQualifier: "after Go when",
  }),
  "## Running the watch",
  "",
  "1. On Go or Resume, the owning space session starts a child loop session (sys_session_create) and sets, in this session and not the loop, the pass timer (sys_timer_set, `seconds` = the plan's interval_s, `repeat` true; save the ID in `series_timer_id`) and the hourly stall check.",
  "2. Each pass: read the metric where it lives and append a point with `at`, `value`, `env` and a short `label`. If the read fails, record that in `status_note`, leave the series alone, and try again next pass; never fabricate or estimate a point.",
  "3. Run the plan's detection rule against the new point: outside the noise band, or SLO burn. Confirm a detection against the rule's repeat requirement before recording it. On a confirmed change, create one `changes` record: `detected_at`, `value`, `previous`, `delta`, and the candidate causes found in the correlation window (deploys, flag ramps, traffic shifts), one line of evidence each.",
  '4. Create a `needs_input` task for the new change with options such as investigate, a known cause, or ignore. After creating or reopening a task linked to a change, re-read the change: if it is now triaged, retire the new task (`skipped`, with a short reason such as "its change was triaged") instead of leaving it waiting — this closes the window between the page\'s own re-read and its write. When the loop sees an `ignored` or `dismissed` change, it stops the related `todo` or `running` work: mark the tasks `skipped` with a short reason.',
  "5. Keep `status_note`, task statuses and `updated_at` current, so the page shows what is happening now.",
  "",
  "## Investigating a change",
  "",
  "The person picks which changes to investigate: a task's options, a free-text answer, or the change card's **Investigate** button. The space session relays the request to the loop, which starts the worker with sys_session_create as its own child (sys_session_create makes the caller the parent; sys_session_send reaches only direct children) and records the worker in the change's `session_id`. If the relay cannot be delivered, return the change to `new` and ask the person to Resume so a loop exists; never leave it `investigating` without a worker. The worker investigates read-only:",
  "",
  "1. Set the change `investigating` (with `if_version`; re-read on conflict), then investigate read-only: read the change sources in the correlation window, match candidate causes against the change's shape and timing, and record each with short evidence in `causes`.",
  "2. Write what was learned to `findings`, one line in `proposed_fix` when a next step is clear, and set `explained` with its evidence when the cause is established. If the cause cannot be established, say so in `findings` and ask the person.",
  "3. A fix may be implemented and its pull request opened without another approval; drive it to merge-ready as review and CI allow. Merging, deploying, rolling back, changing a feature flag, and any change to shared, staging or production systems need a `needs_approval` task and the person's explicit answer.",
  "4. After an approved fix or rollback, the next passes show whether the metric returned to its band; record that in `findings`.",
  "",
  "Never assert a cause without evidence, and never mark a change `ignored` or `dismissed` yourself; the person sets those.",
  "",
  ...workingInParallelGuide({
    coordinator: "loop",
    sharedRecords: "`changes` and `series`",
    workerIntro:
      "Each investigation runs in its own subagent or child session, with its own task whose `session_id` is that session and whose `change_id` names the change.",
    coordinationNote: ", so no point is lost to two writers",
    additionalBullets: [
      "While evaluating or scanning, split the reading: dashboards, queries and sessions can be read side by side.",
      "One worker per change; the loop appends series points so passes stay ordered.",
    ],
  }),
  ...checkingForStallsGuide({
    templateName: "KPI keeper",
    coordinator: "loop",
    workUnit: "watch",
    startCondition: "starts or resumes",
    stopCondition: "is paused, stopped or done",
    staleSigns:
      "an `investigating` change whose session has been quiet for an hour, a due pass that never appended a point, and a fix pull request that moved on or stalled",
  }),
  "## Conventions",
  "",
  "- Write ISO 8601 UTC timestamps throughout.",
  "- Read a record right before replacing it, and retry on a conflict.",
  "- `series.points` holds at most 200 passes and the whole serialized UTF-8 series record must fit within 26,624 bytes plus rule-guard headroom. Thin the oldest passes the detection rule already cleared before each write, keeping the first and newest; shorten notes or labels if needed.",
  "- `changes` is capped at 12 `new` and 3 `investigating` records and 50 total. Before creating one, delete the oldest `explained`, `ignored` or `dismissed` records; keep recent ones for context.",
].join("\n");

export const KPI_KEEPER_REVISION: CreateSpaceRevisionRequest = {
  html: KPI_KEEPER_HTML,
  sdk_version: 1,
  capabilities: ["data.read", "data.write"],
  collections: {
    [KPI_KEEPER_WATCHES_COLLECTION]: KPI_KEEPER_WATCH_SCHEMA,
    [KPI_KEEPER_SUGGESTIONS_COLLECTION]: KPI_KEEPER_SUGGESTION_SCHEMA,
    [KPI_KEEPER_CHANGES_COLLECTION]: KPI_KEEPER_CHANGE_SCHEMA,
    [KPI_KEEPER_TASKS_COLLECTION]: KPI_KEEPER_TASK_SCHEMA,
    [KPI_KEEPER_SERIES_COLLECTION]: KPI_KEEPER_SERIES_SCHEMA,
  },
  guide: KPI_KEEPER_GUIDE,
  constraints: [
    {
      name: "one_watch",
      kind: "max_records",
      collection: KPI_KEEPER_WATCHES_COLLECTION,
      max: 1,
      message:
        "This KPI keeper already watches a KPI. Create another KPI keeper from the template for a new one.",
    },
    {
      name: "open_suggestions",
      kind: "max_records",
      collection: KPI_KEEPER_SUGGESTIONS_COLLECTION,
      max: 30,
      where: { status: "open" },
      message: "There are already 30 open suggestions. Dismiss some before scanning again.",
    },
    {
      name: "retained_suggestions",
      kind: "max_records",
      collection: KPI_KEEPER_SUGGESTIONS_COLLECTION,
      max: 100,
      message:
        "Suggestion history is full. Remove old dismissed suggestions before scanning again.",
    },
    {
      name: "new_changes",
      kind: "max_records",
      collection: KPI_KEEPER_CHANGES_COLLECTION,
      max: 12,
      where: { status: "new" },
      message:
        "There are already 12 untriaged changes. Triaging or dismissing some frees room for new ones.",
    },
    {
      name: "active_investigations",
      kind: "max_records",
      collection: KPI_KEEPER_CHANGES_COLLECTION,
      max: 3,
      where: { status: "investigating" },
      message: "Three changes are already being investigated. Finish one before starting another.",
    },
    {
      name: "retained_changes",
      kind: "max_records",
      collection: KPI_KEEPER_CHANGES_COLLECTION,
      max: 50,
      message: "Change history is full. Delete old explained, ignored or dismissed changes.",
    },
    {
      name: "retained_tasks",
      kind: "max_records",
      collection: KPI_KEEPER_TASKS_COLLECTION,
      max: 100,
      message: "Task history is full. Delete old done, failed or skipped tasks.",
    },
    {
      name: "change_watch",
      kind: "reference",
      collection: KPI_KEEPER_CHANGES_COLLECTION,
      field: "watch_id",
      target: KPI_KEEPER_WATCHES_COLLECTION,
      on_delete: "cascade",
      message: "A change must belong to the watch.",
    },
    {
      name: "task_watch",
      kind: "reference",
      collection: KPI_KEEPER_TASKS_COLLECTION,
      field: "watch_id",
      target: KPI_KEEPER_WATCHES_COLLECTION,
      on_delete: "cascade",
      message: "A task must belong to the watch.",
    },
    {
      name: "series_watch",
      kind: "reference",
      collection: KPI_KEEPER_SERIES_COLLECTION,
      field: "watch_id",
      target: KPI_KEEPER_WATCHES_COLLECTION,
      on_delete: "cascade",
      message: "A metric series must belong to the watch.",
    },
    {
      name: "task_change",
      kind: "reference",
      collection: KPI_KEEPER_TASKS_COLLECTION,
      field: "change_id",
      target: KPI_KEEPER_CHANGES_COLLECTION,
      on_delete: "unset",
    },
  ],
  actions: [
    {
      name: "scan_kpis",
      description:
        "Suggest KPIs for this KPI keeper from the person's recent sessions: list them with " +
        "sys_session_list (about the last 2 weeks, at most 30, preferring the project of this space's " +
        "session; skip this space's own sessions) and read only a little of each: its title, its journal " +
        "when that is available, else its last few messages with sys_session_get_history. Look for " +
        "recurring metrics with an objective or a normal band: error rates, availability, latency, " +
        "throughput, cost, queue depth, flake rates. If params.hint is set, focus on it. Create up to 5 " +
        "`suggestions` records with status `open`: a short title naming the metric and its window, a " +
        "description of why it is worth watching (light Markdown is fine), a draft `metric` (name, unit, " +
        "direction) when it is obvious, and `evidence` (session_id, session title, a one-line note). " +
        "Skip anything matching an existing suggestion (any status) or the `watches` record. Before " +
        "creating suggestions, delete the oldest dismissed records as needed to keep at most 100 total; " +
        "retain the rest for deduplication. Create no more than the available slots under the 30-open " +
        "and 100-total limits. Otherwise read only: do not change code, start anything, or touch " +
        "`watches`. Summary: one line per suggestion, or why nothing promising turned up. Read sessions " +
        "in parallel where you can.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: { hint: text(500) },
      },
    },
    {
      name: "evaluate_watch",
      description:
        "Decide whether this KPI keeper's KPI (its one `watches` record) can be watched, then draft a " +
        'plan or explain what is missing, as the guide\'s "Evaluating the KPI" section says. If ' +
        "params.watch_id is present and does not match the current watch, leave it unchanged, append " +
        "agent feedback that the KPI changed since this context was written, and report `done` asking " +
        "the person to review the current KPI and send the context again. If no watch exists, report " +
        '`failed` with the summary "No KPI picked yet." If watch_id is absent, behave as before. ' +
        "Require the freshly read watch to still be in a pre-start stage (`new`, `evaluating`, `planned` " +
        'or `not_feasible`); otherwise change nothing and report `done`: "It is already running; pause ' +
        'or stop it first." Re-check the stage after any conditional-write conflict before retrying. Set ' +
        "stage `evaluating` first using sys_space_records with `if_version` (SDK `ifVersion`); use " +
        "conditional writes for the results too, re-read and re-check watch_id after conflicts before " +
        "applying changes. Investigate read-only: check that the metric can be read through a connected " +
        "tool (SQL, dashboard or metrics MCP servers) and that each change source can too: deploy " +
        "history, feature-flag change history and traffic data. Fill `feasibility.checks` per source and " +
        "note unavailable ones. Write `metric`; then either set stage `not_feasible` with `reasons` and " +
        "`unblockers` (never invent a metric or source), or write `plan` (metric definition, pass " +
        "procedure, interval_s with the default daily cadence, detection rule, correlation window, " +
        "change sources) and set stage `planned`. params.context is extra information from the person: " +
        "take it into account and add a `feedback` entry (kind `agent`) saying what it changed. Summary: " +
        "the verdict in one sentence, plus the plan's summary or the main blocker. Split the " +
        "investigation across subagents when that is faster. Ignore params.request_id.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: { context: text(4000), request_id: id(100), watch_id: id(100) },
      },
    },
    {
      name: "revise_plan",
      description:
        "The person gave params.feedback on the plan (the page also appends it to the watch's " +
        "`feedback`). If params.watch_id or params.plan_revision is given and does not match the current " +
        "watch or plan, leave the plan unchanged, append agent `feedback` that the plan changed since " +
        "this feedback was written, and report `done` asking the person to review the current plan and " +
        "send the feedback again. Check each supplied binding; if both are missing, behave as before. " +
        "Require the freshly read watch to still be in a pre-start stage (`new`, `evaluating`, `planned` " +
        'or `not_feasible`); otherwise change nothing and report `done`: "It is already running; pause ' +
        'or stop it first." Re-check the stage after any conditional-write conflict before retrying. ' +
        "Apply the revision via sys_space_records using `if_version` (SDK `ifVersion`); on conflict " +
        "re-read and re-check the binding before retrying. Revise `plan` (increment its revision), and " +
        "`metric`, `feasibility` and the detection or correlation settings as needed. Keep stage " +
        "`planned`, or set `not_feasible` with reasons if the feedback shows the KPI cannot be watched. " +
        "Append a `feedback` entry of kind `agent` that says briefly what changed. Do not start " +
        "watching. Summary: what changed. Ignore params.request_id; it identifies the request.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["feedback"],
        properties: {
          feedback: text(4000),
          request_id: id(100),
          watch_id: id(100),
          plan_revision: { type: "number", minimum: 1 },
        },
      },
    },
    {
      name: "start_watch",
      description:
        "The person said go; params.note is optional. Read the watch and plan: if both params.watch_id " +
        "and params.plan_revision are present and either does not match, do not start; leave the stage " +
        "planned, append agent feedback that the plan changed, and report `done`: 'The plan changed " +
        "before it was approved; review it and press Go again.' If either parameter is missing, behave " +
        "as before. If `owner_space_id` is set and differs from this space, adopt the copy as the guide " +
        "says. Get this session ID with sys_session_get_info; refuse if `owner_session_id` names " +
        "another. Check stage `planned` and the same revision, then set `watching`, `owner_session_id` " +
        "to this ID and `owner_space_id` to this space via sys_space_records using `if_version` (SDK " +
        "`ifVersion`); on conflict re-read and recheck rather than starting a changed plan. Start a " +
        "child session (sys_session_create) with the space ID, plan and guide. Record it as this " +
        "action's session and report `done` once the loop and the first pass exist. Then, in this " +
        "session and not the loop session, set the pass timer (sys_timer_set, `seconds` = the plan's " +
        "interval_s, `repeat` true; save it in `series_timer_id`) and the hourly stall check as the " +
        'guide\'s "Checking for stalls" section says, so a stalled loop is noticed and restarted. The ' +
        'guide\'s "Running the watch" section describes the loop. The person approved the plan, not ' +
        "every step: merging, deploying, rolling back, feature-flag changes, and anything touching " +
        "shared, staging or production systems need a `needs_approval` task and respond_to_task. Run " +
        "independent investigations in parallel through subagents or child sessions whenever you can. " +
        "Summary: what the loop does first. Ignore params.request_id.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: {
          note: text(4000),
          request_id: id(100),
          watch_id: id(100),
          plan_revision: { type: "number", minimum: 1 },
        },
      },
    },
    {
      name: "control_watch",
      description:
        "Change the watch's state. If `owner_space_id` is set and differs from this space, adopt as the " +
        "guide says before handling the command. For an adopted copy, Pause or Stop needs no loop; " +
        "Resume starts a new loop and timers here. Otherwise compare this session ID (sys_session_get_info) " +
        "to the watch's owner_session_id; if a loop exists, verify it is this session's child. If " +
        "ownership is missing or different, or the loop is another session's, you must not start a new " +
        "loop, carry out the work or cancel its timers; report `done` that only the person who started " +
        "the watch can control it from their own space session. Only the owner may replace its own ended " +
        "loop; a send refusal is not proof it ended. If sending says the loop is not this session's " +
        "child, do not change state or cancel timers; report the same owner-only message. `pause`: tell " +
        "the local loop, if any, to stop after its current step, then set stage `paused` and cancel both " +
        "timers (sys_timer_cancel), clearing `series_timer_id` and `stall_timer_id`. `resume`: set stage " +
        "`watching` and continue the loop (start a new loop session if the old one ended), setting the " +
        "pass timer and stall check again. `stop`: stop the local loop if any, mark open tasks `skipped`, cancel both " +
        "timers and clear their IDs, set stage `done`, and write `status_note` with the final state: the " +
        "latest reading against the objective, open changes and any investigation or pull request still " +
        "in flight. Summary: the new state.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["command"],
        properties: { command: oneOf("pause", "resume", "stop") },
      },
    },
    {
      name: "measure_now",
      description:
        "Run one pass of the watch now, outside the schedule. If `owner_space_id` is set and differs " +
        "from this space, adopt the copy as the guide says, without touching source timers or loop; do " +
        "not measure while paused. Otherwise verify this session owns the watch and any loop is its " +
        "child; refuse a non-owner with the owner-only message. Read the metric where the plan says, " +
        "append one point with `at`, `value`, `env` and a short `label` (write `series` with " +
        "`if_version`; never fabricate or estimate a point), and run the plan's detection rule as the " +
        'guide\'s "Running the watch" section says, including confirming a detection before recording ' +
        "it. Avoid overlapping a pass the loop is already running. If the metric cannot be read, record " +
        "that in `status_note` and report `failed` with the reason. Reading the metric under the approved " +
        "plan is covered by Go; ask approval only before changing shared or production systems. Summary: " +
        "the reading and whether it is inside the band.",
      params: { type: "object", additionalProperties: false, properties: {} },
    },
    {
      name: "investigate_change",
      description:
        "Open an investigation for one detected change. If `owner_space_id` is set and differs from " +
        "this space, adopt the copy as the guide says, without touching source timers or the loop. " +
        "Otherwise verify this session owns the watch and any loop is its child; refuse a non-owner. " +
        "Read the `changes` record named by params.change_id (it must belong to this watch); if it is " +
        "missing or not `new`, report `done` that there is nothing to do. Otherwise set its status " +
        "`investigating` with sys_space_records using `if_version` (SDK `ifVersion`), re-reading on " +
        "conflict. Do not create the worker here: sys_session_create makes the caller the parent, and " +
        "sys_session_send reaches only this session's direct children. Relay instead: send the change " +
        "ID, params.question and a short instruction to the loop session with sys_session_send. The " +
        "loop creates the worker session with sys_session_create (its own child, so its answers are " +
        'reachable), investigates read-only as the guide\'s "Investigating a change" section says, and ' +
        "records the worker on the change. The worker writes `findings` and `proposed_fix` back with " +
        "`if_version` and sets `explained` when the cause is established. Answers to the worker's tasks " +
        "follow the owner-to-loop-to-worker route of respond_to_task, relayed to the loop's direct " +
        "child. A fix pull request is allowed; merging, deploying, rolling back, feature-flag changes, " +
        "and changing shared, staging or production systems need a `needs_approval` task. " +
        "params.question is extra context from the person: pass it through the relay. If it cannot be " +
        "delivered (the loop ended or refuses), return the change to `new` with `if_version` " +
        "and report `failed` asking the person to Resume the watch; never leave it `investigating` " +
        "without a worker. After the loop creates a task linked to the change, re-read the change: if " +
        "it is now triaged, retire the task (`skipped`, with a reason) instead of leaving it waiting. " +
        "Summary: that the investigation was handed to the loop and what it will check first.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: {
          change_id: id(100),
          question: text(1000),
        },
      },
    },
    {
      name: "respond_to_task",
      description:
        "If `owner_space_id` is set and differs from this space, adopt as the guide says. Before Go, if stage is " +
        "`new`, `evaluating`, `planned` or `not_feasible` and no `owner_session_id`, the receiving space " +
        "session handles this answer itself; no owner or loop is required. Otherwise compare this session ID " +
        "to owner_session_id and follow the guide's owner and child-loop checks. If the task's change is " +
        "`ignored` or `dismissed`, do no work: report `done` that the change was already triaged. If refused, do not " +
        "act or cancel timers; remove only a response whose nonempty response.answer_id equals " +
        "params.answer_id, using `if_version`; re-read on conflict and leave other responses alone. Then report `done` that " +
        "only the person who started the watch can answer. Reject when one asked_at is present and the other is not, " +
        "when both differ, or when a supplied question digest differs; with both timestamps absent, require " +
        "params.question to match the digest in the guide. Leave the task waiting and report `done`. For pre-start if " +
        "params.answer_id is missing, do not act. Before forwarding or acting, if the task waits without a response, " +
        "write decision, text and answer_id via sys_space_records with `if_version` (SDK `ifVersion`); re-read on " +
        "conflict. Act only if nonempty response.answer_id equals params.answer_id, or after Go a legacy response " +
        "has no answer_id and its decision and text match. Otherwise report `done`: 'That question was already answered.' " +
        "Re-read the watch; if Go set an owner, apply the owner checks and route through the loop. For pre-start " +
        "apply the answer to the plan, bump its revision if changed, and move the task on; do not " +
        "start watching. After Go send the task ID and answer to the loop session with sys_session_send, with " +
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
  ],
};
