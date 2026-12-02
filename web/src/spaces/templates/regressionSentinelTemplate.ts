// One space guards one metric. Its fixed page draws records; its space session does the work.
import type { CreateSpaceRevisionRequest } from "../api/spaceApi";
import {
  checkingForStallsGuide,
  SPACE_CHART_HELPERS,
  SPACE_INTERACTION_HELPERS,
  SPACE_KIT_STYLE,
  SPACE_KIT_HELPERS,
  SPACE_QUESTION_HELPERS,
  SPACE_TASK_HELPERS,
  waitingOnPersonGuide,
  workingInParallelGuide,
} from "./templateKit";

const text = (max: number) => ({ type: "string", maxLength: max });
const id = (max: number) => ({ type: "string", minLength: 1, maxLength: max });
const time = text(40);
const oneOf = (...values: string[]) => ({ type: "string", enum: values });
const list = (items: Record<string, unknown>, max: number) => ({
  type: "array",
  items,
  maxItems: max,
});
const number = { type: "number" };

const metric = {
  type: "object",
  properties: {
    name: text(200),
    unit: text(40),
    direction: oneOf("lower", "higher"),
    baseline: number,
    threshold: number,
    how_measured: text(2000),
  },
};
const feedback = list(
  {
    type: "object",
    required: ["text"],
    properties: {
      text: text(4000),
      kind: oneOf("feedback", "go", "context", "agent"),
      at: time,
      by: text(200),
    },
  },
  50,
);
export const SENTINEL_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["title", "stage"],
  properties: {
    title: id(200),
    description: text(4000),
    source: oneOf("suggested", "user"),
    stage: oneOf("new", "evaluating", "planned", "not_feasible", "guarding", "paused", "done"),
    metric,
    feasibility: {
      type: "object",
      properties: {
        verdict: oneOf("feasible", "caveats", "not_feasible"),
        summary: text(4000),
        checks: list(text(500), 20),
        check_details: list(
          {
            type: "object",
            additionalProperties: false,
            required: ["label", "status"],
            properties: { label: id(300), status: oneOf("pass", "warn", "fail"), note: text(500) },
          },
          20,
        ),
      },
    },
    plan: {
      type: "object",
      properties: {
        revision: { type: "number", minimum: 1 },
        summary: text(2000),
        markdown: text(12000),
        interval_s: { type: "number", minimum: 60, maximum: 1000000 },
        noise: text(1000),
        bisect: text(2000),
        fix: text(2000),
      },
    },
    feedback,
    status_note: text(2000),
    owner_session_id: text(100),
    owner_space_id: text(100),
    measurement_timer_id: id(100),
    stall_timer_id: id(100),
    updated_at: time,
  },
};
export const SENTINEL_SUGGESTION_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["title", "status"],
  properties: {
    title: id(200),
    description: text(2000),
    status: oneOf("open", "dismissed"),
    metric,
    source_space_id: text(100),
    evidence: list(text(500), 10),
    updated_at: time,
  },
};
export const SENTINEL_REGRESSION_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["sentinel_id", "title", "status"],
  properties: {
    sentinel_id: id(100),
    title: id(300),
    status: oneOf("investigating", "fixing", "waiting", "resolved", "ignored"),
    detected_at: time,
    value: number,
    baseline: number,
    threshold: number,
    culprit: text(500),
    bisect: list(
      {
        type: "object",
        required: ["commit", "result"],
        properties: { commit: id(200), result: text(300), at: time },
      },
      60,
    ),
    fix: text(4000),
    result: text(4000),
    updated_at: time,
  },
};
export const SENTINEL_TASK_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["sentinel_id", "title", "status"],
  properties: {
    sentinel_id: id(100),
    regression_id: text(100),
    title: id(300),
    detail: text(4000),
    kind: oneOf("measure", "bisect", "fix", "revert", "merge", "deploy", "other"),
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
export const SENTINEL_SERIES_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["sentinel_id", "name", "points"],
  properties: {
    sentinel_id: id(100),
    name: id(200),
    unit: text(40),
    direction: oneOf("lower", "higher"),
    baseline: number,
    threshold: number,
    points: list(
      {
        type: "object",
        required: ["value"],
        properties: {
          value: number,
          at: time,
          commit: text(200),
          env: text(40),
          label: text(200),
          note: text(300),
          regression_id: text(100),
        },
      },
      200,
    ),
    updated_at: time,
  },
};

const STYLE = `
${SPACE_KIT_STYLE}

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
section.card { margin-top: 0; }
.row .spacer { flex: 1; }
svg.chart { display: block; width: 100%; height: 250px; overflow: visible; }
.chart text { fill: var(--muted); font-size: 11px; }
.chart .grid { stroke: var(--grid); }
.chart .series { fill: none; stroke: var(--series-1); stroke-width: 2; }
.chart .reference { stroke: var(--ref); stroke-dasharray: 4 3; }
.chart .threshold { stroke: var(--ref); stroke-dasharray: 1 3; }
.icon.unknown { background: var(--muted); }
.chart-table { overflow-x: auto; }

`;

const PAGE_SCRIPT = `
(async () => {
  "use strict";
  const OPEN = ["pending", "queued", "running", "needs_input"];
  const NEEDS = ["needs_approval", "needs_input", "blocked"];
  const COLLS = ["sentinels", "suggestions", "regressions", "tasks", "series"];
  const POLL_INTERVALS = { sentinels: 3000, suggestions: 20000, regressions: 15000, tasks: 7500, series: 15000 };
  const ACTION_TRACK_LIMIT = 60;
  const ui = { demo: false, preview: false, confirm: null, open: {}, flash: null };
  const pagination = (() => { ${SPACE_KIT_HELPERS} return { watchEveryPage, mergeKnown }; })();
  ${SPACE_INTERACTION_HELPERS}
  ${SPACE_QUESTION_HELPERS}
  ${SPACE_TASK_HELPERS}
  const chartHelpers = (() => { ${SPACE_CHART_HELPERS} return { niceTicks, metricChartBounds, metricChartReferences }; })();
  function append(node, children) { for (const child of children) { if (child === null || child === undefined || child === false) continue; if (Array.isArray(child)) append(node, child); else node.append(typeof child === "object" && child.nodeType ? child : document.createTextNode(String(child))); } }
  function h(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "value") node.value = value;
      else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? "" : String(value));
    }
    const required = attrs && attrs["data-omnigent-requires"];
    if (required && ((client && !client.can(required)) || ui.demo || ui.preview)) node.disabled = true;
    append(node, children); return node;
  }
  const badge = (label, tone) => h("span", { class: "badge " + (tone || "") }, h("span", { class: "dot", "aria-hidden": "true" }), label);
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  // Kit candidate: safely render Markdown in template content.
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

  const rel = (value) => { const n = Date.parse(value || ""); return isFinite(n) ? new Date(n).toLocaleString() : ""; };
  const nowIso = () => new Date().toISOString();
  const isNum = (value) => typeof value === "number" && isFinite(value);
  function scheduleText(seconds) {
    if (!isNum(seconds) || seconds <= 0) return "Schedule not set";
    for (const [unit, size] of [["day", 86400], ["hour", 3600], ["minute", 60]]) {
      if (seconds >= size && seconds % size === 0) { const count = seconds / size; return "every " + (count === 1 ? unit : count + " " + unit + "s"); }
    }
    return "every " + seconds + " seconds";
  }
  const STAGE = { new: ["Metric picked", "accent"], evaluating: ["Checking metric", "accent"], planned: ["Plan ready", "warn"], not_feasible: ["Not workable", "crit"], guarding: ["Guarding", "good"], paused: ["Paused", "warn"], done: ["Finished", ""] };
  function stepper(stage) {
    const active = stage === "new" ? 0 : ["evaluating", "not_feasible"].includes(stage) ? 1 : stage === "planned" ? 2 : 3;
    return h("nav", { class: "stepper", "aria-label": "Sentinel progress" }, ["Metric", "Check", "Plan", "Guarding"].map((label, index) => h("div", { class: "step " + (index < active ? "done" : index === active ? (stage === "not_feasible" ? "failed" : "current") : ""), "aria-current": index === active ? "step" : null }, (index + 1) + " · " + label + (index < active ? " ✓" : ""))));
  }

  let client;
  try { client = await window.omnigent.connect(); } catch (error) { document.getElementById("main").replaceChildren(h("p", { class: "error" }, "Could not connect: " + msg(error))); return; }
  document.documentElement.dataset.theme = client.ui.colorScheme === "dark" ? "dark" : "light";
  ui.preview = client.context.preview === true; ui.demo = ui.preview;
  const cols = Object.fromEntries(COLLS.map((name) => [name, client.data.collection(name)]));
  const live = Object.fromEntries(COLLS.map((name) => [name, new Map()]));
  const complete = Object.fromEntries(COLLS.map((name) => [name, false]));
  const loaded = Object.fromEntries(COLLS.map((name) => [name, false]));
  const conn = Object.fromEntries(COLLS.map((name) => [name, "loading"]));
  const fresh = new Map(), busy = new Set(), unresolved = new Map(), unresolvedAnswers = new Map(), errs = new Map(), drafts = {}, sentAnswers = new Map();
  const actions = new Map(), tracked = [], recent = [], unresolvedTargets = new Map(), unresolvedRequests = new Map();
  const pendingCreates = {};
  // Count in-flight sends too, so concurrent receipts cannot exceed three progress-watch batches.
  const progressCapacityReached = () => tracked.length + busy.size >= ACTION_TRACK_LIMIT;
  let pendingCreate = null, renderQueued = false;
  const chartObserver = typeof window.ResizeObserver === "function" ? new window.ResizeObserver(() => drawChart(current())) : null;
  window.addEventListener("resize", () => drawChart(current()));
  const example = {
    sentinels: [{ id: "example", value: { title: "Guard build time", stage: "guarding", metric: { name: "Build time", unit: "s", direction: "lower", baseline: 60, threshold: 66 }, feasibility: { verdict: "feasible", summary: "Repeatable locally.", check_details: [{ label: "Build command is available", status: "pass", note: "The local benchmark runs." }, { label: "Noise is bounded", status: "pass", note: "Repeated runs stay within the threshold." }] }, plan: { revision: 1, summary: "Measure hourly and bisect regressions.", interval_s: 3600 }, feedback: [{ kind: "feedback", text: "Use the local benchmark." }, { kind: "agent", text: "Added a local measurement." }], status_note: "Watching for regressions." } }],
    suggestions: [], regressions: [{ id: "r1", value: { sentinel_id: "example", title: "Build time rose above 66 s", status: "fixing", culprit: "Commit c4", bisect: [{ commit: "c2", result: "good" }, { commit: "c4", result: "bad" }], fix: "Fix branch opened for review." } }],
    tasks: [{ id: "t1", value: { sentinel_id: "example", title: "Approve merging the fix", kind: "merge", status: "needs_approval", ask: "Merge the fix after review?" } }],
    series: [{ id: "s1", value: { sentinel_id: "example", name: "Build time", unit: "s", baseline: 60, threshold: 66, points: [{ value: 60 }, { value: 61 }, { value: 59 }, { value: 69 }, { value: 68 }] } }],
  };
  const demo = Object.fromEntries(COLLS.map((name) => [name, new Map(example[name].map((doc) => [doc.id, { ...doc, version: "example" }]))]));
  const store = () => ui.demo ? demo : live;
  function scheduleRender() { if (!renderQueued) { renderQueued = true; setTimeout(() => { renderQueued = false; render(); }, 16); } }
  function setLocal(name, doc) { markFresh(fresh, name, doc.id, doc); live[name].set(doc.id, doc); scheduleRender(); }
  function current() { return [...store().sentinels.values()].sort((a, b) => (b.createdAt || "").localeCompare(a.createdAt || ""))[0] || null; }
  function binding(key, doc) { return recordBinding(doc, key === "eval" ? null : doc && doc.value.plan ? doc.value.plan.revision ?? null : null); }
  function sameBinding(key, original, doc) { return sameRecordBinding(original, doc, key === "eval" ? null : doc && doc.value.plan ? doc.value.plan.revision ?? null : null); }
  function invalidateRetries(map) {
    const c = [...map.values()].sort((a, b) => (b.createdAt || "").localeCompare(a.createdAt || ""))[0] || null;
    for (const key of ["eval", "rev", "go"]) {
      const error = errs.get(key);
      if (!error || !error.binding || sameBinding(key, error.binding, c)) continue;
      if (unresolved.has(key)) errs.set(key, { message: "An earlier request belonged to a different target or plan; check its status.", binding: error.binding });
      else errs.delete(key);
    }
  }
  function preStartRetryBlock(key, original) {
    const c = current(), bound = original || (errs.get(key) && errs.get(key).binding);
    if (bound && !sameBinding(key, bound, c)) return "The target or plan changed.";
    if (c && unresolvedTargets.has(key) && unresolvedTargets.get(key) !== c.id) return "The target changed.";
    const allowed = key === "eval" ? ["new", "evaluating", "not_feasible"] : ["planned"];
    const recovery = key === "eval" && unresolved.has(key) && c && c.value.stage === "planned";
    if (!c || (!allowed.includes(c.value.stage) && !recovery)) return "The sentinel moved past this step.";
    if (["eval", "rev", "go"].some((other) => other !== key && busy.has(other))) return "Another request is being sent.";
    const names = { eval: "evaluate_metric", rev: "revise_plan", go: "start_guard" };
    if ([...actions.values()].some((a) => OPEN.includes(a.status) && Object.values(names).includes(a.action) && !(unresolved.has(key) && a.action === names[key]))) return "Another action is running.";
    return "";
  }
  function questionChanged(taskId, oldQuestion, doc) {
    const sent = sentAnswers.get(taskId);
    if (sent && sent.question === oldQuestion) sentAnswers.delete(taskId);
    const actionKey = "resp:" + taskId + ":a", pending = unresolvedAnswers.get(actionKey);
    if (pending && pending.question === oldQuestion) unresolvedAnswers.delete(actionKey);
    for (const key of ["resp:" + taskId, actionKey]) { const error = errs.get(key); if (error && error.question === oldQuestion) errs.delete(key); }
    const key = "resp:" + taskId;
    if (!errs.has(key)) errs.set(key, { message: "The question changed. Review it before answering." });
    if (doc) setLocal("tasks", doc); else scheduleRender();
  }
  const tools = createActionTools({ client, actions, tracked, recent, busy, unresolved, unresolvedByKey: unresolvedAnswers, unresolvedTargets, unresolvedRequests, errs, scheduleRender,
    isDisabled: () => ui.demo || ui.preview || !client.can("action") || progressCapacityReached(), hideProgress: () => ui.demo, isProtected: (key) => ["eval", "rev", "go"].includes(key), blockedKey: "discard", openStatuses: OPEN,
    isKeyProtected: (key, name) => ["respond_to_task", "scan_metrics", "control_guard", "measure_now"].includes(name), retryBlockedReason: preStartRetryBlock,
    recoveredMessage: "The earlier request finished. Review the current plan before continuing.",
    currentTarget: current, bindingFor: binding, sameBinding,
    sameTarget: (bound) => { const c = current(); return !!c && c.id === bound.targetId && (c.createdAt || null) === bound.createdAt; },
    invalidateRetries: () => invalidateRetries(live.sentinels), taskQuestion, getTask: (taskId) => live.tasks.get(taskId), questionChanged, answerLock, randomId,
    textFields: { scan_metrics: ["hint", 500], evaluate_metric: ["context", 4000], revise_plan: ["feedback", 4000], start_guard: ["note", 4000], respond_to_task: ["text", 4000] },
  });
  function request(key, name, params, after, original, taskQuestionValue) {
    if (progressCapacityReached()) { errs.set(key, { message: "Wait for action progress before requesting more work." }); scheduleRender(); return Promise.resolve(null); }
    const pre = ["eval", "rev", "go"].includes(key);
    if (pre) {
      if (protectedBusy()) return Promise.resolve(null);
      const c = current(), allowed = key === "eval" ? ["new", "evaluating", "not_feasible"] : ["planned"];
      if (!c || !allowed.includes(c.value.stage) || (key === "go" && (!c.value.plan || !isNum(c.value.plan.revision)))) { errs.set(key, { message: "Review the current plan before continuing." }); scheduleRender(); return Promise.resolve(null); }
    }
    return tools.act(key, name, params, undefined, after, false, taskQuestionValue, original);
  }
  function setSnapshot(name, items, isComplete) {
    const previous = live[name];
    const map = mergeSnapshot(pagination.mergeKnown, previous, items, isComplete, fresh, name, Date.now());
    if (name === "sentinels") {
      if (pendingCreate && map.has(pendingCreate.id) && retireObservedCreate(pendingCreate, pendingCreate.id)) { errs.delete("pick"); delete pendingCreates.pick; pendingCreate = null; }
      invalidateRetries(map);
    }
    if (name === "tasks") {
      for (const [taskId, sent] of sentAnswers) {
        const doc = map.get(taskId);
        if (!doc || doc.value.response || !NEEDS.includes(doc.value.status)) sentAnswers.delete(taskId);
        else if (taskQuestion(doc.value) !== sent.question) questionChanged(taskId, sent.question);
      }
      for (const [key, pending] of unresolvedAnswers) {
        if (!key.startsWith("resp:")) continue;
        const doc = map.get(pending.taskId);
        if (!doc || doc.value.response || !NEEDS.includes(doc.value.status)) { unresolvedAnswers.delete(key); errs.delete(key); }
        else if (taskQuestion(doc.value) !== pending.question) questionChanged(pending.taskId, pending.question);
      }
    }
    live[name] = map; loaded[name] = true; complete[name] = isComplete; scheduleRender();
  }
  function renderConn() {
    const states = COLLS.map((name) => conn[name]);
    document.getElementById("conn").textContent = states.includes("reconnecting") ? "Reconnecting…" : states.includes("stale") ? "Offline, showing last data" : states.includes("loading") ? "Loading…" : "";
  }
  COLLS.forEach((name, index) => {
    const collection = {
      list: (options) => cols[name].list(options),
      watch: (handler, options) => cols[name].watch((snapshot) => {
        if (conn[name] !== snapshot.status) { conn[name] = snapshot.status; renderConn(); }
        if (snapshot.status === "live" || (snapshot.status === "stale" && snapshot.items.length)) handler(snapshot);
      }, options),
    };
    pagination.watchEveryPage(collection, (items, done) => setSnapshot(name, items, done), { intervalMs: POLL_INTERVALS[name], limit: 100, walkEveryMs: 60000, walkDelayMs: index * 12000 });
  });
  async function run(key, fn, prefix, lock, question) {
    lock = lock || key;
    if (ui.demo || ui.preview || busy.has(lock)) return false;
    busy.add(lock); errs.delete(key); scheduleRender();
    try { await fn(); return true; } catch (error) {
      if (question && key.startsWith("resp:")) { const taskId = key.slice(5), doc = live.tasks.get(taskId); if (doc && taskQuestion(doc.value) !== question) { questionChanged(taskId, question); return false; } }
      errs.set(key, { question, message: (prefix || "") + msg(error), retry: error && error.code === "QUESTION_CHANGED" ? null : () => run(key, fn, prefix, lock, question) }); return false;
    } finally { busy.delete(lock); scheduleRender(); }
  }
  async function mutate(name, docId, edit) {
    for (let attempt = 0; attempt < 4; attempt++) {
      const doc = await cols[name].get(docId); if (!doc) throw new Error("It was deleted meanwhile.");
      const value = edit(JSON.parse(JSON.stringify(doc.value)), doc); if (value === null) return doc;
      try { const saved = await cols[name].replace(docId, value, { ifVersion: doc.version }); setLocal(name, saved); return saved; }
      catch (error) { if (error.code !== "CONFLICT") throw error; }
    }
    throw new Error("It kept changing. Try again.");
  }
  function field(fieldId, attrs) {
    const draftKey = (attrs && attrs.draftKey) || fieldId;
    const options = Object.assign({}, attrs, { id: fieldId, value: drafts[draftKey] || "" });
    delete options.multiline; delete options.draftKey;
    const node = h(attrs && attrs.multiline ? "textarea" : "input", options);
    const target = current();
    node.__focusKey = draftKey + ":" + (target ? target.id + ":" + (target.createdAt || "") : "");
    node.addEventListener("input", () => { drafts[draftKey] = node.value; }); return node;
  }
  function errLine(key) {
    const e = errs.get(key); if (!e) return null;
    const writeRetry = key === "pick" || key === "discard" || key === "feedback" || key.startsWith("dismiss:") || (key.startsWith("resp:") && !key.endsWith(":a"));
    const blocked = e.retry && !writeRetry && progressCapacityReached() ? "Wait for action progress before retrying." : e.retry && ["eval", "rev", "go"].includes(key) ? preStartRetryBlock(key) : "";
    return h("p", { class: "error", role: "alert" }, e.message, e.retry ? h("button", { type: "button", class: "link", "data-omnigent-requires": writeRetry ? "write" : "action", disabled: !!blocked, onclick: e.retry }, "Retry") : null, blocked ? " " + blocked : null);
  }
  function detailsBox(key, title, content) { const node = h("details", { class: "card" }, h("summary", {}, title), content); node.open = !!ui.open[key]; node.addEventListener("toggle", () => { ui.open[key] = node.open; }); return node; }
  const refAttrs = (doc, label) => ui.demo ? {} : { "data-omnigent-ref": "tasks/" + doc.id, "data-omnigent-label": label };
  const openSessionBtn = (sessionId) => sessionId && !ui.demo ? h("button", { type: "button", class: "small", onclick: () => client.navigation.openSession(sessionId, { display: "tab" }).catch(() => {}) }, "Open session") : null;
  function actionStatus(...names) {
    const action = names.map((name) => tools.openAction(name)).find(Boolean) || tools.lastTracked(...names);
    if (!action) return null;
    const title = { scan_metrics: "Find metrics", evaluate_metric: "Evaluate metric", revise_plan: "Revise plan", start_guard: "Start guarding", control_guard: "Update guard", measure_now: "Measure now", respond_to_task: "Task response" }[action.action] || "Action";
    if (OPEN.includes(action.status)) return h("div", { class: "row sub small-text", role: "status" }, h("span", { class: "spinner" }), title + " (" + action.status.replace(/_/g, " ") + ")", openSessionBtn(action.sessionId || (action.sessionIds || [])[0]));
    return h("div", { class: "stack small-text", role: "status" }, h("div", { class: action.status === "done" ? "sub" : "error" }, title + " · " + (action.status === "done" ? "Finished" : "Ended: " + action.status.replace(/_/g, " "))), action.summary ? md(action.summary, "small-text") : null);
  }
  const TASK = { todo: ["To do", ""], running: ["Running", "accent"], needs_approval: ["Needs approval", "warn"], needs_input: ["Needs input", "warn"], blocked: ["Blocked", "serious"], done: ["Done", "good"], failed: ["Failed", "crit"], skipped: ["Skipped", ""] };
  const mine = (name, c) => [...store()[name].values()].filter((doc) => c && doc.value.sentinel_id === c.id);
  const answerOf = (task) => { const sent = sentAnswers.get(task.id); return sent && sent.question === taskQuestion(task.value) ? sent.response : null; };
  const waiting = (task) => NEEDS.includes(task.value.status) && !task.value.response && !answerOf(task);
  const { needsPanel, tasksCard } = createTaskCards({ h, ui, busy, drafts, field, respondTask, refAttrs, badge, TASK, NEEDS, md, errLine, getTasks: (c) => mine("tasks", c), getRelated: (task) => task.value.regression_id && store().regressions.get(task.value.regression_id), sentAnswers, waiting, rel, openSessionBtn, detailsBox, questionOf: (task) => taskQuestion(task.value), lockFor: answerLock, answerOf, isAnswerLocked: (key, q) => { const pending = unresolvedAnswers.get(key); return !!(pending && pending.question === q); } });
  async function addFeedback(c, text, kind, draftId) {
    return saveTextEntry({ text, draftId, drafts, canWrite: client.can("write"), run, key: "feedback", errorPrefix: "Sent, but saving feedback failed: ", save: async () => {
      await mutate("sentinels", c.id, (value) => { const entry = { text, kind, at: nowIso() }; value.updated_at = nowIso(); fitTextList(value, "feedback", entry, 50, RECORD_BUDGET, "There is no room for this feedback."); return value; });
    } });
  }
  function adoptAnswer(task, question, response, doc) {
    if (!doc.value.response && NEEDS.includes(doc.value.status)) return false;
    const sent = sentAnswers.get(task.id);
    if (sent && sent.question === question) sentAnswers.delete(task.id);
    setLocal("tasks", doc);
    if (doc.value.response && !sameAnswer(doc.value.response, response)) { errs.set("resp:" + task.id, { question, message: "Someone already answered this." }); scheduleRender(); }
    return true;
  }
  function respondTask(task, decision, text) {
    const key = "resp:" + task.id, q = taskQuestion(task.value);
    const response = { decision, text: text || "", answer_id: randomId("answer"), at: nowIso() };
    const viewer = client.context.viewer && client.context.viewer.displayName; if (viewer) response.by = viewer;
    return request(key + ":a", "respond_to_task", { task_id: task.id, decision, text: text || "", asked_at: task.value.asked_at || "", answer_id: response.answer_id, question: questionDigest(q) }, async () => {
      const latest = live.tasks.get(task.id);
      if (latest && adoptAnswer(task, q, response, latest)) return;
      if (!latest || taskQuestion(latest.value) !== q) { questionChanged(task.id, q); return; }
      sentAnswers.set(task.id, { question: q, response });
      const draftKey = answerLock("resp-" + task.id, q);
      if ((drafts[draftKey] || "") === (text || "")) drafts[draftKey] = "";
      if (client.can("write")) await run(key, async () => {
        let shortened = false;
        await mutate("tasks", task.id, (value, doc) => applyFirstAnswer(value, doc, q, response, {
          adopt: (current) => adoptAnswer(task, q, response, current), questionOf: taskQuestion,
          questionChanged: (current) => questionChanged(task.id, q, current), now: nowIso,
          fit: (value) => { fitTextToBytes(value, value.response, "text", RECORD_BUDGET, "The task has no room for this answer."); shortened = value.response.text !== response.text; },
        }));
        if (shortened) { errs.set(key, { question: q, message: "The full answer was sent, but its saved copy was shortened to fit." }); scheduleRender(); }
      }, "Sent, but saving the answer failed: ", answerLock(key + ":save", q), q);
    }, undefined, q);
  }
  function protectedBusy() { return unresolved.size > 0 || [...unresolvedAnswers.keys()].some((key) => key.startsWith("resp:")) || [...busy].some((key) => ["eval", "rev", "go"].includes(key) || key.startsWith("resp:")) || [...actions.values()].some((a) => OPEN.includes(a.status) && ["evaluate_metric", "revise_plan", "start_guard", "respond_to_task"].includes(a.action)); }
  async function pick(suggestion) {
    if (ui.demo || ui.preview || !client.can("write") || busy.has("pick") || (pendingCreate && pendingCreate.key !== (suggestion ? suggestion.id : "own"))) return;
    if (!complete.sentinels || current()) return;
    if (!pendingCreate && suggestion && (busy.has("dismiss:" + suggestion.id) || !live.suggestions.get(suggestion.id) || live.suggestions.get(suggestion.id).value.status !== "open")) return;
    const title = suggestion ? suggestion.value.title : (drafts.title || "").trim();
    if (!title) { errs.set("pick", { message: "Name a metric first." }); scheduleRender(); return; }
    const key = suggestion ? suggestion.id : "own";
    const value = suggestion ? { title, description: suggestion.value.description || "", metric: suggestion.value.metric, source: "suggested", stage: "new", updated_at: nowIso() } : { title, description: (drafts.description || "").trim(), source: "user", stage: "new", updated_at: nowIso() };
    if (!pendingCreate) pendingCreates.pick = pendingCreate = { key, id: randomId("metric"), value: JSON.parse(JSON.stringify(value)), observed: false };
    const pending = pendingCreate;
    busy.add("pick"); errs.delete("pick"); scheduleRender();
    try {
      const created = await settlePendingCreate(pendingCreates, "pick", (entry) => cols.sentinels.create(entry.value, { id: entry.id, idempotencyKey: entry.id }), msg);
      if (pendingCreate === pending) pendingCreate = pendingCreates.pick || null;
      if (created) setLocal("sentinels", created);
    } catch (error) {
      if (pending.observed) return;
      if (pendingCreate === pending) pendingCreate = pendingCreates.pick || null;
      errs.set("pick", { message: msg(error), retry: () => pick(suggestion) });
    } finally { busy.delete("pick"); scheduleRender(); }
  }
  async function dismissSuggestion(suggestion) {
    if (!client.can("write") || pendingCreate || busy.has("pick")) return;
    const key = "dismiss:" + suggestion.id;
    await run(key, () => mutate("suggestions", suggestion.id, (value) => {
      if (value.status !== "open") return null;
      value.status = "dismissed"; value.updated_at = nowIso(); return value;
    }));
  }
  async function discard(c) {
    if (!client.can("write") || protectedBusy() || pendingCreate || busy.has("pick")) return;
    await run("discard", async () => {
      const doc = await cols.sentinels.get(c.id);
      if (!doc || !["new", "evaluating", "planned", "not_feasible"].includes(doc.value.stage) || !sameBinding("rev", binding("rev", c), doc) || protectedBusy()) throw new Error("The target changed or an action is running. Review it first.");
      await cols.sentinels.delete(c.id, { ifVersion: doc.version }); markFresh(fresh, "sentinels", c.id, null); live.sentinels.delete(c.id); ui.confirm = null; scheduleRender();
    });
  }
  function metricsFor(c) {
    const series = mine("series", c)[0], v = series ? series.value : {}, m = c.value.metric || {};
    const points = (v.points || []).filter((point) => isNum(point.value)).slice(-200);
    return { points, name: v.name || m.name || c.value.title, unit: v.unit || m.unit || "", baseline: isNum(v.baseline) ? v.baseline : m.baseline, threshold: isNum(v.threshold) ? v.threshold : m.threshold };
  }
  const formatMetric = (value, unit) => isNum(value) ? String(Number(value.toPrecision(5))) + (unit ? " " + unit : "") : "—";
  function tiles(c) {
    const metric = metricsFor(c), latest = metric.points[metric.points.length - 1];
    const openRegressions = mine("regressions", c).filter((doc) => !["resolved", "ignored"].includes(doc.value.status)).length;
    const tile = (label, value, note) => h("div", { class: "tile" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value), note ? h("div", { class: "note" }, note) : null);
    return h("div", { class: "tiles" }, tile("Latest " + metric.name, latest ? formatMetric(latest.value, metric.unit) : "—", latest && latest.at ? rel(latest.at) : "No measurements yet"), tile("Baseline", formatMetric(metric.baseline, metric.unit)), tile("Regression threshold", formatMetric(metric.threshold, metric.unit)), tile("Open regressions", String(openRegressions), "Investigating or fixing"));
  }
  function chart(c) {
    const metric = metricsFor(c), { points, baseline, threshold } = metric;
    const values = points.map((point) => point.value).concat([baseline, threshold].filter(isNum));
    if (!values.length) return h("section", { class: "card" }, h("h3", {}, "Measurements"), h("p", { class: "muted" }, "No measurements yet."));
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg"); svg.setAttribute("class", "chart"); svg.setAttribute("role", "img"); svg.setAttribute("aria-label", metric.name + " measurements with baseline and regression threshold");
    const showTable = !!ui.open["measurement-table"];
    const table = showTable ? h("div", { class: "chart-table" }, h("table", { class: "data" }, h("thead", {}, h("tr", {}, ["Measurement", "Value", "Time", "Revision", "Environment"].map((title) => h("th", { scope: "col" }, title)))), h("tbody", {}, points.map((point, index) => h("tr", {}, h("td", {}, "#" + (index + 1)), h("td", {}, formatMetric(point.value, metric.unit)), h("td", {}, rel(point.at) || "—"), h("td", {}, point.commit || "—"), h("td", {}, point.env || "—")))))) : null;
    return h("section", { class: "card" }, h("div", { class: "row" }, h("h3", {}, metric.name + " over measurements"), h("span", { class: "spacer" }), h("button", { type: "button", class: "small", "aria-expanded": showTable ? "true" : "false", onclick: () => { ui.open["measurement-table"] = !showTable; scheduleRender(); } }, showTable ? "Hide table" : "Table")), h("div", { class: "legend" }, h("span", {}, h("span", { class: "sw", style: "width:10px;height:10px;border:1.5px solid var(--series-1);border-radius:50%" }), "Measurement"), isNum(baseline) ? h("span", {}, h("span", { class: "sw", style: "width:14px;border-top:1.5px dashed var(--ref)" }), "Baseline: " + formatMetric(baseline, metric.unit)) : null, isNum(threshold) ? h("span", {}, h("span", { class: "sw", style: "width:14px;border-top:1.5px dotted var(--ref)" }), "Threshold: " + formatMetric(threshold, metric.unit)) : null), svg, table);
  }
  // Kit candidate: redraw a bounded chart at its container's pixel width.
  function drawChart(c) {
    const svg = document.querySelector("svg.chart");
    if (!svg || !c) return;
    const metric = metricsFor(c), { points, baseline, threshold } = metric;
    const values = points.map((point) => point.value).concat([baseline, threshold].filter(isNum));
    if (!values.length) return;
    const { lo, hi, scale } = chartHelpers.metricChartBounds(values);
    const width = Math.max(180, Math.round(svg.getBoundingClientRect().width || 600)), height = 250;
    const margin = { left: 56, right: 74, top: 12, bottom: 26 };
    const plotWidth = width - margin.left - margin.right, plotHeight = height - margin.top - margin.bottom;
    const x = (index) => margin.left + (points.length <= 1 ? plotWidth / 2 : index * plotWidth / (points.length - 1));
    const yScaled = (value) => margin.top + (hi - value) * plotHeight / (hi - lo), y = (value) => yScaled(value / scale);
    svg.setAttribute("viewBox", "0 0 " + width + " " + height); svg.setAttribute("width", String(width)); svg.setAttribute("height", String(height)); svg.replaceChildren();
    function draw(tag, attrs, text) { const node = document.createElementNS("http://www.w3.org/2000/svg", tag); for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value)); if (text) node.textContent = text; svg.appendChild(node); return node; }
    for (const tick of chartHelpers.niceTicks(lo, hi, 5).filter((t) => isNum(t * scale))) { const at = yScaled(tick); draw("line", { x1: margin.left, x2: width - margin.right, y1: at, y2: at, class: "grid" }); draw("text", { x: margin.left - 8, y: at + 4, "text-anchor": "end" }, (tick * scale).toPrecision(3)); }
    const references = chartHelpers.metricChartReferences({ baseline, threshold });
    const labels = references.map((ref) => y(ref.v));
    if (labels.length === 2 && Math.abs(labels[0] - labels[1]) < 24) { const middle = (labels[0] + labels[1]) / 2, upper = labels[0] <= labels[1] ? 0 : 1; labels[upper] = middle - 12; labels[1 - upper] = middle + 12; }
    references.forEach((ref, index) => { const at = y(ref.v); draw("line", { x1: margin.left, x2: width - margin.right, y1: at, y2: at, class: ref.label === "Threshold" ? "threshold" : "reference" }); draw("text", { x: width - margin.right + 6, y: labels[index] }, ref.label); });
    if (points.length > 1) draw("polyline", { class: "series", points: points.map((point, index) => x(index) + "," + y(point.value)).join(" ") });
    points.forEach((point, index) => { const marker = draw("circle", { cx: x(index), cy: y(point.value), r: 3.5, fill: "var(--surface)", stroke: "var(--series-1)" }); const title = document.createElementNS("http://www.w3.org/2000/svg", "title"); title.textContent = "Measurement " + (index + 1) + ": " + formatMetric(point.value, metric.unit) + (point.at ? " · " + rel(point.at) : ""); marker.appendChild(title); });
    if (points.length) for (const index of [...new Set([0, Math.round((points.length - 1) / 2), points.length - 1])]) draw("text", { x: x(index), y: height - 8, "text-anchor": "middle" }, "#" + (index + 1));
  }
  function feasibilityCard(value) {
    const f = value.feasibility;
    if (!f) return null;
    const verdict = { feasible: ["good", "pass", "✓", "Workable"], caveats: ["warn", "warn", "!", "Workable, with caveats"], not_feasible: ["crit", "fail", "✕", "Not workable right now"] }[f.verdict] || ["warn", "unknown", "?", "Not yet determined"];
    const checks = f.check_details && f.check_details.length ? f.check_details : f.checks || [];
    return h("section", { class: "card", "aria-label": "Feasibility" }, h("h3", {}, "Feasibility"), h("div", { class: "verdict " + verdict[0] }, h("span", { class: "icon " + verdict[1], "aria-hidden": "true" }, verdict[2]), verdict[3]), f.summary ? h("p", { class: "sub" }, f.summary) : null, h("ul", { class: "checks" }, checks.map((entry) => {
      const check = typeof entry === "string" ? { label: entry, status: "unknown" } : entry;
      const symbol = { pass: "✓", warn: "!", fail: "✕" }[check.status] || "?";
      const status = ["pass", "warn", "fail"].includes(check.status) ? check.status : "unknown";
      return h("li", {}, h("span", { class: "icon " + status, "aria-label": status === "unknown" ? "Status not recorded" : status }, symbol), h("div", {}, h("div", { class: "t" }, check.label || "Check"), check.note ? h("div", { class: "sub small-text" }, check.note) : null));
    })));
  }
  function metricCard(c) {
    const metric = metricsFor(c), definition = c.value.metric || {};
    return h("section", { class: "card", "aria-label": "Metric" }, h("h3", {}, "Metric"), h("dl", { class: "kv" }, h("dt", {}, "Name"), h("dd", {}, metric.name), definition.direction ? [h("dt", {}, "Direction"), h("dd", {}, definition.direction === "higher" ? "Higher is better" : "Lower is better")] : null, isNum(metric.baseline) ? [h("dt", {}, "Baseline"), h("dd", {}, formatMetric(metric.baseline, metric.unit))] : null, isNum(metric.threshold) ? [h("dt", {}, "Threshold"), h("dd", {}, formatMetric(metric.threshold, metric.unit))] : null, definition.how_measured ? [h("dt", {}, "Measured by"), h("dd", {}, definition.how_measured)] : null));
  }
  function regressionsCard(c) {
    const rows = mine("regressions", c);
    return h("section", { class: "card" }, h("h3", {}, "Regressions"), rows.length ? rows.map((doc) => h("div", { class: "item" }, h("strong", {}, doc.value.title), " · " + doc.value.status, doc.value.culprit ? h("p", {}, "Culprit: " + doc.value.culprit) : null, (doc.value.bisect || []).map((step) => h("div", { class: "small-text" }, step.commit + ": " + step.result)), doc.value.fix ? h("p", {}, doc.value.fix) : null)) : h("p", { class: "muted" }, "No regressions found."));
  }
  function render() {
    const root = document.getElementById("main");
    if (!root) return;
    const c = current(), active = document.activeElement;
    const focus = active && root.contains(active) && active.id && active.__focusKey !== undefined ? { id: active.id, key: active.__focusKey, start: active.selectionStart, end: active.selectionEnd, direction: active.selectionDirection } : null;
    document.getElementById("crumb").textContent = c ? c.value.title : "Keep a metric from regressing";
    const needs = c ? mine("tasks", c).filter(waiting) : [];
    const planWaiting = !!c && c.value.stage === "planned" && !protectedBusy() && !["evaluate_metric", "revise_plan", "start_guard"].some((name) => tools.openAction(name));
    const pillText = planWaiting && !needs.length ? "Plan waiting for your go" : needs.length ? (needs.length + (planWaiting ? 1 : 0)) + " waiting on you" : "";
    const planPill = document.getElementById("plan-waiting");
    planPill.replaceChildren(...(pillText ? [h("button", { type: "button", class: "needs-pill", onclick: () => { const card = document.querySelector(".attn-target"); if (card && card.scrollIntoView) card.scrollIntoView({ behavior: "smooth", block: "start" }); } }, "⚑ " + pillText)] : []));
    const out = [];
    if (ui.demo) out.push(h("div", { class: "notice demo" }, "Example data; editing and actions are off.", !ui.preview ? h("button", { type: "button", "data-example-close": "true", onclick: () => { ui.demo = false; ui.confirm = null; scheduleRender(); } }, "Leave example") : null));
    if (!ui.demo && !COLLS.every((name) => loaded[name])) { root.replaceChildren(h("p", {}, "Loading…")); return; }
    if (!c) {
      out.push(h("h2", {}, "What should stay fast?"), h("p", { class: "sub" }, "Choose one metric to guard against regressions."), stepper("new"));
      out.push(h("div", { class: "grid2" }, h("section", { class: "card stack" }, h("h3", {}, "Suggest metrics"), h("p", {}, "Look at recent sessions and finished Hill climber spaces."), field("hint", { "data-omnigent-requires": "action", placeholder: "Optional focus", maxlength: 500 }), h("button", { type: "button", "data-omnigent-requires": "action", disabled: busy.has("scan") || unresolvedAnswers.has("scan") || !!tools.openAction("scan_metrics"), onclick: () => request("scan", "scan_metrics", (drafts.hint || "").trim() ? { hint: drafts.hint.trim() } : {}) }, "Find metrics"), errLine("scan"), actionStatus("scan_metrics")),
        h("section", { class: "card stack" }, h("h3", {}, "Name a metric"), field("title", { "data-omnigent-requires": "write", placeholder: "e.g. Build time", maxlength: 200 }), field("description", { "data-omnigent-requires": "write", multiline: true, placeholder: "How and where can it be measured?", maxlength: 4000 }), h("button", { type: "button", class: "primary", "data-omnigent-requires": "write", disabled: !complete.sentinels || busy.has("pick") || !!pendingCreate, onclick: () => pick(null) }, "Guard this metric"), errLine("pick"))));
      const suggestions = [...store().suggestions.values()].filter((suggestion) => suggestion.value.status === "open");
      if (suggestions.length) out.push(h("h4", {}, "Suggestions · " + suggestions.length), h("div", { class: "sugg-list" }, suggestions.map((suggestion) => h("section", { class: "card sugg" }, h("strong", {}, suggestion.value.title), h("p", { class: "sub" }, suggestion.value.description || ""), h("div", { class: "row actions" }, h("button", { type: "button", "data-omnigent-requires": "write", disabled: !complete.sentinels || busy.has("pick") || !!pendingCreate || busy.has("dismiss:" + suggestion.id), onclick: () => pick(suggestion) }, "Guard this"), h("button", { type: "button", "data-omnigent-requires": "write", disabled: busy.has("pick") || !!pendingCreate || busy.has("dismiss:" + suggestion.id), onclick: () => dismissSuggestion(suggestion) }, "Dismiss")), errLine("dismiss:" + suggestion.id)))));
      if (!ui.preview) out.push(h("button", { type: "button", onclick: () => { ui.demo = true; ui.confirm = null; scheduleRender(); } }, "See an example"));
    } else {
      const v = c.value, pre = ["new", "evaluating", "planned", "not_feasible"].includes(v.stage), pending = protectedBusy();
      const stage = STAGE[v.stage] || ["Status unavailable", ""];
      out.push(h("div", { class: "row" }, badge(stage[0], stage[1]), v.source ? h("span", { class: "muted small-text" }, v.source === "suggested" ? "Suggested from your sessions" : "You chose this metric") : null), h("h2", { style: "margin-top:6px" }, v.title), v.description ? md(v.description, "sub") : null, stepper(v.stage));
      if (v.owner_space_id && v.owner_space_id !== client.context.app.id) out.push(h("div", { class: "notice" }, "Copied from another space. Resume continues the sentinel here."));
      out.push(errLine("scan"), errLine("eval"), errLine("rev"), errLine("go"), errLine("feedback"), errLine("control"), errLine("measure"));
      out.push(actionStatus("scan_metrics"), actionStatus("evaluate_metric", "revise_plan", "start_guard"), actionStatus("respond_to_task"));
      if (pre && v.status_note) out.push(h("p", { class: "sub" }, v.status_note));
      const discardControl = () => ui.confirm === "discard" ? confirmInline(h, () => { ui.confirm = null; }, scheduleRender, "Discard this metric?", "Discard", () => discard(c), pending || busy.has("discard") || !!pendingCreate || ui.demo || ui.preview || !client.can("write")) : h("button", { type: "button", "data-omnigent-requires": "write", disabled: pending || busy.has("discard") || !!pendingCreate, onclick: () => { ui.confirm = "discard"; scheduleRender(); } }, "Pick a different metric");
      if (pre) {
        if (needs.length) out.push(needsPanel(needs));
        if (["new", "evaluating", "not_feasible"].includes(v.stage)) out.push(h("section", { class: "card stack" }, h("h3", {}, v.stage === "evaluating" ? "Checking the metric" : "Check the metric"), h("p", {}, v.stage === "evaluating" ? (pending ? "An action is in progress. Wait for it to finish." : "Check action progress; if the evaluation stopped, retry it or choose a different metric.") : "Check repeatability, noise, schedule and available tools before planning."), field("context", { "data-omnigent-requires": "action", multiline: true, placeholder: "Measurement context (optional)" }), h("div", { class: "row" }, h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: pending, onclick: () => request("eval", "evaluate_metric", (drafts.context || "").trim() ? { sentinel_id: c.id, context: drafts.context.trim() } : { sentinel_id: c.id }, undefined, binding("eval", c)) }, v.stage === "evaluating" ? "Retry evaluation" : "Evaluate"), discardControl()), errLine("discard")));
        if (v.stage === "planned") out.push(h("section", { id: "plan-card", class: "card stack" + (planWaiting ? " attn-soft attn-target" : "") }, h("div", { class: "row" }, h("h3", {}, "Plan · revision " + (v.plan && v.plan.revision || 1)), h("span", { class: "spacer" }), planWaiting ? badge("Waiting for your go", "warn") : null), h("p", { class: "t" }, v.plan && v.plan.summary || "Review the plan before starting."), v.plan && v.plan.markdown ? md(v.plan.markdown) : null, v.metric && v.metric.how_measured ? h("p", {}, "Measurement: " + v.metric.how_measured) : null, v.plan && isNum(v.plan.interval_s) ? h("p", {}, "Schedule: " + scheduleText(v.plan.interval_s)) : null, v.plan && v.plan.noise ? h("p", {}, "Noise: " + v.plan.noise) : null, v.plan && v.plan.bisect ? h("p", {}, "Bisect: " + v.plan.bisect) : null, v.plan && v.plan.fix ? h("p", {}, "Fix: " + v.plan.fix) : null, h("h4", {}, "Your call"), field("feedback", { "data-omnigent-requires": "action", multiline: true, placeholder: "Feedback, or leave blank and press Go" }), h("div", { class: "row" }, h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: pending || !v.plan || !isNum(v.plan.revision), onclick: () => { const text = (drafts.feedback || "").trim(); const params = { sentinel_id: c.id }; if (v.plan && isNum(v.plan.revision)) params.plan_revision = v.plan.revision; if (text) params.note = text; return request("go", "start_guard", params, () => addFeedback(c, text || "Go", "go", "feedback"), binding("go", c)); } }, "Go: start guarding"), h("button", { type: "button", "data-omnigent-requires": "action", disabled: pending || !v.plan || !isNum(v.plan.revision), onclick: () => { const text = (drafts.feedback || "").trim(); if (!text) { errs.set("rev", { message: "Add feedback before revising the plan." }); scheduleRender(); return; } if (v.plan && isNum(v.plan.revision)) return request("rev", "revise_plan", { sentinel_id: c.id, plan_revision: v.plan.revision, feedback: text }, () => addFeedback(c, text, "feedback", "feedback"), binding("rev", c)); } }, "Revise plan"), discardControl()), errLine("discard")));
        const feasibility = feasibilityCard(v); out.push(h("div", { class: "grid2", style: "margin-bottom:14px" }, feasibility, metricCard(c)));
        if (mine("series", c).length) out.push(chart(c));
        if (mine("regressions", c).length) out.push(regressionsCard(c));
        if (mine("tasks", c).length) out.push(tasksCard(c));
      } else {
        const copied = v.owner_space_id && v.owner_space_id !== client.context.app.id;
        const controlBusy = ui.demo || ui.preview || !client.can("action") || busy.has("control") || busy.has("measure") || unresolvedAnswers.has("control") || unresolvedAnswers.has("measure") || !!tools.openAction("control_guard") || !!tools.openAction("measure_now") || !!tools.openAction("start_guard");
        const control = (command) => request("control", "control_guard", { command });
        out.push(h("div", { class: "row", style: "margin-bottom:14px" }, v.stage === "guarding" ? h("button", { type: "button", "data-omnigent-requires": "action", disabled: controlBusy, onclick: () => control("pause") }, "Pause") : null,
          v.stage === "paused" || (copied && v.stage === "guarding") ? h("button", { type: "button", "data-omnigent-requires": "action", disabled: controlBusy, onclick: () => control("resume") }, "Resume") : null,
          v.stage === "done" ? h("button", { type: "button", "data-omnigent-requires": "action", disabled: controlBusy, onclick: () => control("resume") }, "Guard again") : null,
          v.stage !== "done" ? (ui.confirm === "stop" ? confirmInline(h, () => { ui.confirm = null; }, scheduleRender, "Stop guarding this metric?", "Stop", () => control("stop"), controlBusy) : h("button", { type: "button", class: "danger", "data-omnigent-requires": "action", disabled: controlBusy, onclick: () => { ui.confirm = "stop"; scheduleRender(); } }, "Stop")) : null,
          v.stage === "guarding" && !copied ? h("button", { type: "button", "data-omnigent-requires": "action", disabled: controlBusy, onclick: () => request("measure", "measure_now", {}) }, "Measure now") : null, v.status_note ? h("span", { class: "sub small-text" }, v.status_note) : null));
        out.push(actionStatus("control_guard", "measure_now"));
        if (needs.length) out.push(needsPanel(needs));
        out.push(tiles(c), chart(c), h("div", { class: "grid2" }, regressionsCard(c), tasksCard(c)));
        const feasibility = feasibilityCard(v); if (feasibility) out.push(feasibility);
      }
      const conversation = conversationCard(h, ui.open, scheduleRender, rel, c.id, v.feedback || [], false); if (conversation) out.push(conversation);
    }
    root.replaceChildren(...out.filter(Boolean));
    if (focus) {
      const next = document.getElementById(focus.id);
      if (next && next.__focusKey === focus.key && !next.disabled) {
        next.focus({ preventScroll: true });
        try { if (focus.start !== null && focus.start !== undefined) next.setSelectionRange(focus.start, focus.end, focus.direction); } catch (_) {}
      }
    }
    if (chartObserver) { chartObserver.disconnect(); const svg = document.querySelector("svg.chart"); if (svg) chartObserver.observe(svg); }
    drawChart(c);
  }
  render();
})();
`;

export const REGRESSION_SENTINEL_HTML = `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Regression sentinel</title><style>${STYLE}</style></head><body><div class="topbar"><h1 class="row" style="gap:6px"><svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2 4 5v6c0 5 3 8 8 11 5-3 8-6 8-11V5z M12 7v5 M12 16h.01" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"/></svg>Regression sentinel</h1><span id="crumb" class="crumb"></span><span class="spacer"></span><span id="plan-waiting"></span><span id="conn" class="sub" role="status"></span></div><main id="main"><p>Connecting…</p></main><script>${PAGE_SCRIPT}</script></body></html>`;

const PLANNING_STAGE_GUARD =
  "Before planning work and every write, freshly read the sentinel and require its stage to be `new`, `evaluating`, `planned`, or `not_feasible`. Otherwise refuse without changing anything and report `done` with a short summary that the sentinel has already started; pause or stop it if needed. Use if_version for each write; after any conditional-write conflict re-read and re-check the stage before retrying.";

export const REGRESSION_SENTINEL_GUIDE = [
  "# Regression sentinel",
  "",
  "Guard one metric in this space. Suggest a number from the person's recent sessions or their own finished Hill climber spaces, or use one they name. Evaluate, plan, ask for Go, then measure on the approved schedule. Do not claim success without a measurement.",
  "",
  "## Discover and evaluate",
  "",
  "Use sys_session_list and read short histories. sys_space_list lists only the person's own spaces: inspect their published Hill climbers with sys_space_describe and sys_space_records using each space_id; a person can also provide a readable space ID or link. Skip inaccessible or unpublished spaces. A completed climb's metric and best measured result can suggest a baseline; do not assume its metric is still reproducible. Read other spaces, never change them.",
  "",
  "Investigate read-only before Go: define one metric and direction, a reproducible local, CI, or dev/staging measurement and baseline, measurement noise and a threshold beyond that noise, the available cadence and cost, and the tools and MCP servers required. Check that required tools are connected. Write feasibility `check_details` with a label, pass/warn/fail status and note for each check; keep any older `checks` strings as history without inventing their status. If no reliable scheduled measurement exists, set `not_feasible` with blockers and ask the person; do not invent a baseline. Otherwise draft `plan`: summary, markdown with command and environment, baseline, noise, absolute threshold and direction, schedule, bisect procedure and success criteria for a fix; set `interval_s` to the agreed interval in seconds and bump plan revision on changes. Set stage `planned`.",
  "",
  PLANNING_STAGE_GUARD,
  "",
  "## Ownership, copies and timers",
  "",
  "Start guarding only when a freshly read sentinel is `planned` and its ID and plan revision match the Go request. After any conditional-write conflict, re-read and re-check the stage, ID and revision before retrying; refuse without creating a loop or timers if any condition no longer holds.",
  "",
  "Before Go, a receiving space session handles answers to tasks in `new`, `evaluating`, `planned` or `not_feasible` with no owner itself, after the question and first-answer checks below; incorporate the answer in evaluation or the plan, bump a changed plan's revision, move the task on and do not start guarding. Go conditionally records `owner_session_id` and `owner_space_id` together with stage `guarding`. After Go, only that space session may control the sentinel, own its timers, or relay answers. Check sys_session_get_info; if the owner differs or a known loop is another session's child, refuse without messaging it or cancelling its timers. On refusal, remove only a response with this nonempty answer_id using if_version; leave other answers alone. These are agent instructions, not server-enforced.",
  "",
  "If a set `owner_space_id` differs from this space's ID, the sentinel was copied. Adopt before handling an action: never message the source loop or cancel its timers. Clear both timer IDs without sys_timer_cancel. Using if_version, clear copied task session IDs, return running tasks to todo with a note, and make an in-flight fix or revert `blocked` with a fresh asked_at and options to drive it here or leave it to the original. Conditionally claim the sentinel for this session and space; if it was guarding, set it paused with agent feedback and status_note that Resume continues here. On conflict re-read and refuse if another session claimed it. For a task answer without a local loop, the owner starts a paused local loop and relays it without resuming work. Resume creates this space's own loop and timers; Pause or Stop need no source loop. A missing owner_space_id alone does not prove a copy.",
  "",
  "The space session owns both repeating timers. On Go or Resume, set a measurement timer with sys_timer_set using the approved plan's interval_s and repeat true, save its ID as `measurement_timer_id`, and set the separate hourly stall timer below. A timer wakes this space session, not the child loop; the owner sends the loop a measurement request via sys_session_send. Avoid overlapping measurements. If the interval is below 120 seconds, sys_timer_set is absent, or it reports durable false, record the limitation in status_note and ask the person how to schedule measurements; do not claim monitoring is durable. Pause or Stop cancels only this session's timers and clears their IDs. This template uses the measurement timer; do not create a second measurement schedule through an automation.",
  "",
  "## Measurement and regression response",
  "",
  "The loop measures as planned, appends timestamped points with revision/commit and environment, and compares each with the baseline and absolute regression threshold in the correct direction. Confirm a threshold crossing against noise and repeats; create a `regressions` record and `tasks`. Bisect to a culprit with each commit and result recorded in `bisect`; preserve unknown or inconclusive outcomes. Investigate independent work in parallel, but serialize measurements sharing a machine or environment. Implement a fix on a branch; pushing the branch and opening its reviewable PR are allowed without another approval. Drive the PR through review and CI to merge-ready, addressing actionable review feedback and failures; do not merge without approval. Alternatively propose a revert, without performing it. Never assert a culprit or fix without evidence.",
  "",
  "Merging, deploying, reverting, quarantining, flag ramps, and changes to shared, staging or production environments require a `needs_approval` task and the person's explicit answer before proceeding. Measurements under the approved plan, including reads in CI or staging, are covered by Go; changes to those environments are not. The Go decision approves the monitoring plan, not these later operations. A fix PR remains open until approved and merged by an authorized person. Record links and status, then verify the fix by measuring the guarded metric again.",
  "",
  "## Records and retention",
  "",
  "`sentinels` contains one record; `suggestions` contains at most 30 open and 100 total, retaining dismissed suggestions for deduplication where possible. Each `regressions`, `tasks` and `series` record references its `sentinel_id`; deleting a pre-start sentinel cascades its dependent records. Keep complete records within 26,624 UTF-8 bytes to leave room in the rule guard. Keep at most 50 feedback entries, 200 measurement points and 60 bisect steps; thin old points without losing the baseline or newest point. Tasks stay within 20,480 bytes before a response and 26,624 after; shorten old details first. Use ISO 8601 UTC timestamps and conditional writes with if_version; re-read on conflict.",
  "",
  ...waitingOnPersonGuide({
    additionalWaitingClause: "; a planned sentinel also waits for Go",
    legacyAnswerQualifier: "after Go only, when",
    preStartAnswer:
      "For pre-start require params.answer_id. Re-read the sentinel before acting; if Go happened, follow the owner/loop path. For pre-start, apply the answer directly; after Go send task ID, answer, asked_at, question and answer_id to the loop, which rechecks and relays only to its direct child. ",
  }),
  ...workingInParallelGuide({
    coordinator: "loop",
    sharedRecords: "`regressions` and `series`",
    workerIntro: "Assign each bisect or fix task to its own worker.",
    coordinationNote: "; serialize shared measurements",
  }),
  "Before the stall instructions below, verify ownership and adopt any copy as above; never cancel a copied source timer. A send refusal alone is not proof that a child ended; only the owner may replace its own ended loop.",
  "",
  ...checkingForStallsGuide({
    templateName: "Regression sentinel",
    coordinator: "loop",
    workUnit: "sentinel",
    startCondition: "starts or resumes",
    stopCondition: "is paused, stopped or done",
    staleSigns:
      "running measurements or bisects without updates for an hour, and fix PRs that moved on or stalled",
  }),
].join("\n");

export const REGRESSION_SENTINEL_REVISION: CreateSpaceRevisionRequest = {
  html: REGRESSION_SENTINEL_HTML,
  sdk_version: 1,
  capabilities: ["data.read", "data.write"],
  guide: REGRESSION_SENTINEL_GUIDE,
  collections: {
    sentinels: SENTINEL_SCHEMA,
    suggestions: SENTINEL_SUGGESTION_SCHEMA,
    regressions: SENTINEL_REGRESSION_SCHEMA,
    tasks: SENTINEL_TASK_SCHEMA,
    series: SENTINEL_SERIES_SCHEMA,
  },
  constraints: [
    { name: "one_sentinel", kind: "max_records", collection: "sentinels", max: 1 },
    {
      name: "open_suggestions",
      kind: "max_records",
      collection: "suggestions",
      max: 30,
      where: { status: "open" },
    },
    { name: "retained_suggestions", kind: "max_records", collection: "suggestions", max: 100 },
    ...["regressions", "tasks", "series"].map((collection) => ({
      name: collection + "_sentinel",
      kind: "reference" as const,
      collection,
      field: "sentinel_id",
      target: "sentinels",
      on_delete: "cascade" as const,
    })),
  ],
  actions: [
    {
      name: "scan_metrics",
      description:
        "Suggest up to five measurable metrics from recent sessions and the person's own finished Hill climber spaces, as the guide says. sys_space_list enumerates only their own spaces; a supplied readable space ID or link is also eligible. Use sys_space_describe and sys_space_records to read its published `climbs` and `series`, never write another space. Prefer finished climbs with a measured best result as a candidate baseline. Honor params.hint. Deduplicate against all suggestions and the current sentinel, retain at most 100 suggestions and 30 open (delete oldest dismissed only as needed), and write `open` suggestions with evidence. Do not change the sentinel or run experiments.",
      params: { type: "object", additionalProperties: false, properties: { hint: text(500) } },
    },
    {
      name: "evaluate_metric",
      description:
        PLANNING_STAGE_GUARD +
        " Read the single sentinel and refuse without changing it if its ID differs from params.sentinel_id; report done and ask the person to review the changed target. Otherwise check its metric, direction, baseline, reproducibility, noise, schedule, environment, and connected tools/MCP servers without changing code or shared environments. Write feasibility. If it cannot be measured reliably on a schedule, set `not_feasible` and explain blockers. Otherwise draft the plan and set `planned`, as the guide says. Take params.context into account. Ignore params.request_id; it identifies the request.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["sentinel_id"],
        properties: { sentinel_id: id(100), context: text(4000), request_id: id(100) },
      },
    },
    {
      name: "revise_plan",
      description:
        PLANNING_STAGE_GUARD +
        " Read the sentinel and refuse if params.sentinel_id or params.plan_revision differs from its current ID or plan revision. Do not change the plan; report done and ask the person to review the changed target or plan. If the same sentinel still exists, append brief agent feedback explaining the refusal. Otherwise use params.feedback to revise the plan, metric, measurement, threshold, schedule and bisect/fix approach as needed. Increment the plan revision and keep stage `planned`, or set `not_feasible` with reasons. Append brief agent feedback; do not start guarding. Ignore params.request_id.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["sentinel_id", "plan_revision", "feedback"],
        properties: {
          sentinel_id: id(100),
          plan_revision: { type: "number", minimum: 1 },
          feedback: text(4000),
          request_id: id(100),
        },
      },
    },
    {
      name: "start_guard",
      description:
        "The person said Go. Before making any change, freshly read the sentinel and plan and require stage `planned`, a matching sentinel ID and plan revision from params.sentinel_id and params.plan_revision. If any condition fails, report `done` and refuse without creating a loop or timers or changing the sentinel; ask the person to review its current state. Get this session ID with sys_session_get_info. If owner_space_id is set and differs from this space, adopt the copy as the guide says, then re-read and re-check the same conditions; otherwise refuse a different owner. Conditionally set stage `guarding`, owner_session_id and owner_space_id to this session and space with sys_space_records if_version; after a conflict re-read and re-check the stage, ID and revision before retrying. Only after the conditional claim succeeds create this session's child loop and record it on the action, then set the measurement and hourly stall timers in this space session as the guide says. The person approved the plan, not merging, deploying, reverting, quarantining, flag ramps or changes to shared environments: ask first. Pushing a fix branch and opening a PR are allowed. Ignore params.request_id.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["sentinel_id", "plan_revision"],
        properties: {
          sentinel_id: id(100),
          plan_revision: { type: "number", minimum: 1 },
          note: text(4000),
          request_id: id(100),
        },
      },
    },
    {
      name: "control_guard",
      description:
        "Pause, resume or stop the sentinel. If a set owner_space_id differs from this space, adopt the copy as the guide says without messaging the source loop or cancelling its timers. Otherwise verify this session is the owner and any loop is its child; refuse other sessions. Pause stops this space's loop after its current step and cancels this space's timers. Resume starts or resumes this space's own loop and both timers. Stop ends the loop, clears this space's timers, records the current status and sets `done`. For an adopted copy Pause or Stop needs no source loop. Only the owner may replace its ended child; a send refusal does not prove it ended.",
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
        "Request one measurement under the approved plan. If a set owner_space_id differs from this space, adopt it as the guide says, without touching source timers or loop; do not measure while paused. Otherwise verify the current session owns the sentinel and the loop is its child. Refuse a non-owner. Send a measurement request to the loop, avoiding overlap; it records the point and handles a confirmed regression as the guide says. Measurements under the approved plan are covered by Go, including reads in CI or staging. Ask approval before changing shared, staging or production environments.",
      params: { type: "object", additionalProperties: false, properties: {} },
    },
    {
      name: "respond_to_task",
      description:
        "If a set owner_space_id differs from this space, adopt the copy as the guide says. Before Go, in `new`, `evaluating`, `planned` or `not_feasible` with no owner, this receiving session handles the answer directly; no loop is required. Otherwise verify this session owns the sentinel and the loop is its child; refuse a non-owner and clear only a response whose nonempty answer_id matches params.answer_id with if_version. Re-read on conflict. Apply the guide's asked_at and question digest checks before acting: reject a mismatch or missing legacy digest. For pre-start require params.answer_id. If a waiting task has no response, conditionally write it with if_version. Act only on matching response.answer_id; after Go a legacy ID-less response may match decision and text. If another answer won, do nothing. Re-read the sentinel: if Go set an owner, use the owner/loop path. Before Go incorporate the answer into evaluation or plan, bump a changed plan revision, and move the task on. After Go relay task ID, answer, asked_at, question and answer_id to this session's loop with sys_session_send; the loop rechecks and relays to its direct child. Do not send directly to a grandchild. For an adopted copy without a local loop, start a paused local loop to handle the answer without resuming monitoring. A repeated answer after the task moved on is a no-op.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["task_id", "decision"],
        properties: {
          task_id: id(100),
          decision: oneOf("approve", "reject", "answer"),
          text: text(4000),
          asked_at: time,
          answer_id: id(100),
          question: text(64),
        },
      },
    },
  ],
};
