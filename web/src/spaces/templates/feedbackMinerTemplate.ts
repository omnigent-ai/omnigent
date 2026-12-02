// Feedback miner template: one space per product area, from naming its feedback sources to a
// recurring pass that groups feedback into themes and tracks each theme's count over time. Its
// page is fixed and draws everything from records; the space session does the work through the
// actions. The style and script are plain modern JavaScript and CSS inside template literals:
// keep them free of backticks, `${`, and unescaped backslashes.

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

export const FEEDBACK_MINER_MINERS_COLLECTION = "miners";
export const FEEDBACK_MINER_SUGGESTIONS_COLLECTION = "suggestions";
export const FEEDBACK_MINER_SOURCES_COLLECTION = "sources";
export const FEEDBACK_MINER_THEMES_COLLECTION = "themes";
export const FEEDBACK_MINER_TASKS_COLLECTION = "tasks";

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
const minerId = text(100);

const evidence = (max: number) =>
  list(
    {
      type: "object",
      required: ["title"],
      properties: { session_id: text(100), title: text(300), note: text(1000) },
    },
    max,
  );

// The area and everything decided about it: its sources, the workability check, plan and
// conversation. Records keep no personal data; see the guide's privacy section.
export const FEEDBACK_MINER_MINER_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["title", "stage"],
  properties: {
    title: id(200),
    description: text(4000),
    sources_hint: list(text(300), 8),
    source: oneOf("suggested", "user"),
    stage: oneOf("new", "evaluating", "planned", "not_feasible", "mining", "paused", "done"),
    evidence: evidence(20),
    feasibility: {
      type: "object",
      properties: {
        verdict: oneOf("feasible", "caveats", "not_feasible"),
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
        cadence_s: { type: "number", minimum: 120, maximum: 1000000 },
        max_themes: { type: "number", minimum: 1, maximum: 24 },
        filters: list(text(500), 20),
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
    cadence_timer_id: id(100),
    stall_timer_id: id(100),
    pending_pass: {
      type: "object",
      additionalProperties: false,
      required: ["pass_id", "deltas"],
      properties: {
        pass_id: id(100),
        deltas: list(
          {
            type: "object",
            additionalProperties: false,
            required: ["theme_id", "delta"],
            properties: { theme_id: id(100), delta: number },
          },
          24,
        ),
      },
    },
    updated_at: time,
  },
};

// A candidate area from scanning the person's sessions.
export const FEEDBACK_MINER_SUGGESTION_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["title", "status"],
  properties: {
    title: id(200),
    description: text(2000),
    sources_hint: list(text(300), 8),
    evidence: evidence(10),
    status: oneOf("open", "picked", "dismissed", "not_feasible", "saved"),
    updated_at: time,
  },
};

// One feedback source the miner reads: where it is, whether it checked out, and the per-source
// checkpoint the loop resumes from. The checkpoint never stores message contents.
export const FEEDBACK_MINER_SOURCE_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["miner_id", "title", "kind", "status"],
  properties: {
    miner_id: minerId,
    title: id(300),
    kind: oneOf(
      "support_tickets",
      "issue_tracker",
      "chat_channel",
      "usage_data",
      "survey",
      "other",
    ),
    location: text(500),
    tools: text(500),
    filters: text(1000),
    check: {
      type: "object",
      properties: {
        verdict: oneOf("readable", "unavailable", "unverified"),
        note: text(1000),
        checked_at: time,
      },
    },
    checkpoint: text(300),
    last_pass: time,
    items_seen: number,
    status: oneOf("active", "skipped"),
    updated_at: time,
  },
};

// One theme: its running per-period counts, short paraphrased examples with source references,
// and where it went if it was promoted. Examples carry no names, addresses or verbatim quotes.
export const FEEDBACK_MINER_THEME_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["miner_id", "title", "status"],
  properties: {
    miner_id: minerId,
    title: id(300),
    summary: text(2000),
    status: oneOf("tracking", "proposed", "promoted_spec", "promoted_target", "dismissed"),
    counts: list(
      {
        type: "object",
        required: ["value"],
        properties: { at: time, period: text(40), value: number },
      },
      52,
    ),
    trend: oneOf("new", "rising", "steady", "falling"),
    total: number,
    examples: list(
      {
        type: "object",
        required: ["source"],
        properties: { source: text(200), ref: text(200), note: text(500) },
      },
      10,
    ),
    spec: text(12000),
    target: text(4000),
    last_pass_id: id(100),
    updated_at: time,
  },
};

// A work item; approval, input and blocked tasks can wait on the person.
export const FEEDBACK_MINER_TASK_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["miner_id", "title", "status"],
  properties: {
    miner_id: minerId,
    theme_id: text(100),
    title: id(300),
    detail: text(4000),
    kind: oneOf("check_source", "mine", "analyze", "draft_spec", "write_target", "review", "other"),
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

// The pass-accounting algorithm the guide specifies, as an executable reference: applying a
// pass's recorded delta twice is a no-op, and recovery re-applies the recorded delta only, so
// an interrupted pass never double-counts or loses earlier contributions.
export interface PassAccountingTheme {
  counts: { period: string; value: number }[];
  total: number;
  last_pass_id?: string;
}
export function applyRecordedDelta(
  theme: PassAccountingTheme,
  passId: string,
  period: string,
  delta: number,
): "applied" | "skipped" {
  if (theme.last_pass_id === passId) return "skipped";
  const entry = theme.counts.find((count) => count.period === period);
  if (entry) entry.value += delta;
  else theme.counts.push({ period, value: delta });
  theme.total += delta;
  theme.last_pass_id = passId;
  return "applied";
}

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
.theme-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 12px; }
.theme-card { display: flex; flex-direction: column; gap: 6px; margin-bottom: 0; }
.theme-card .actions { margin-top: auto; padding-top: 6px; }
`;

const PAGE_BODY = `<div class="topbar">
  <h1 class="row" style="gap:6px"><svg width="20" height="18" viewBox="0 0 20 18" aria-hidden="true"><path d="M2 10 Q2 4 8 4 L14 2 C16 1.5 17 2.5 17 4 L17 14 C17 15.5 16 16.5 14 16 L8 14 Q2 14 2 10 Z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/><path d="M6 14 L7 17 L10 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/></svg>Feedback miner</h1>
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
  const COLLS = ["miners", "suggestions", "sources", "themes", "tasks"];
  // The host limits serialized action params to 8 KiB; leave 128 bytes of headroom.
  const ACTION_PARAMS_BUDGET = 8192 - 128;
  const ACTION_TEXT_FIELDS = { scan_sessions: ["hint", 500], evaluate_sources: ["context", 4000], revise_plan: ["feedback", 4000], start_mining: ["note", 4000], promote_theme: ["note", 1000], respond_to_task: ["text", 4000] };
  const ui = { demo: false, preview: false, confirm: null, open: {} };
  const pagination = (() => {
    ${SPACE_KIT_HELPERS}
    return { watchEveryPage, mergeKnown };
  })();

  ${SPACE_INTERACTION_HELPERS}
  ${SPACE_QUESTION_HELPERS}
  ${SPACE_TASK_HELPERS}
  const chartHelpers = (() => { ${SPACE_CHART_HELPERS} return { niceTicks, metricChartBounds }; })();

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
  function fmt(v) {
    if (!isNum(v)) return "—";
    const a = Math.abs(v);
    if (a >= 1000) return v.toLocaleString(undefined, { maximumFractionDigits: 0 });
    return v.toLocaleString(undefined, { maximumFractionDigits: a >= 100 ? 1 : 2 });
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
  function inlineMd(text, cls) {
    const span = document.createElement("div");
    span.className = cls || "desc";
    span.innerHTML = mdInline(String(text || "").replace(/\\s+/g, " ")); // mdInline escapes first
    return span;
  }
  const byCreated = (a, b) => (a.createdAt || "").localeCompare(b.createdAt || "");

  // ---------- example miner (made-up, in memory only) ----------
  const DEMO_COUNTS = (values) => values.map((value, i) => ({
    at: new Date(Date.now() - (values.length - 1 - i) * 7 * 86400 * 1000).toISOString(),
    period: "W" + (45 + i), value,
  }));
  const demoAt = (i) => new Date(Date.now() - (12 - i) * 7 * 3600 * 1000 - 40 * 60 * 1000).toISOString();
  const DEMO = {
    miners: [{ id: "x", value: {
      title: "Feedback about the reports feature", source: "suggested", stage: "mining",
      description: "A weekly pass over the support ticket queue, the reports chat channel and the usage dashboard for the reports feature. It groups new feedback into themes and tracks each theme's count over time.",
      evidence: [{ title: "Triage the reports backlog", note: "Several tickets about exports and report loading" }, { title: "Weekly product sync notes", note: "The same complaints came up in the reports channel" }],
      feasibility: { verdict: "feasible", checks: [
        { label: "Ticket queue readable", status: "pass", note: "Sample read returned 12 recent tickets." },
        { label: "Chat channel readable", status: "pass", note: "Sample read returned recent channel history." },
        { label: "Usage dashboard readable", status: "fail", note: "The dashboard tool is not connected in this space." }] },
      plan: { revision: 2, summary: "Weekly pass over two readable sources; track up to 24 themes.",
        markdown: "### Sources\\n- Support ticket queue, filtered to the reports feature.\\n- Reports chat channel, last 7 days each pass.\\n\\n### Excluded for now\\n- The usage dashboard: its tool is not connected in this space; add it later with Revise plan.\\n\\n### Each pass\\n- Read items newer than each source's checkpoint.\\n- Group them into themes and update each theme's count.\\n- Report anything waiting on you.",
        cadence_s: 604800, max_themes: 24,
        filters: ["Tickets mentioning reports or exports", "Channel messages from the last 7 days"] },
      feedback: [{ text: "Skip the usage dashboard until its tool is connected here.", kind: "feedback", at: "2026-11-24T10:02:00Z" }, { text: "Added it as a skipped source; the pass works without it.", kind: "agent", at: "2026-11-24T10:10:00Z" }, { text: "Go", kind: "go", at: "2026-11-24T10:15:00Z" }],
      status_note: "Last pass: 3 themes tracked, 23 new mentions.", updated_at: demoAt(12) } }],
    suggestions: [],
    sources: [
      { id: "so1", value: { miner_id: "x", title: "Support ticket queue", kind: "support_tickets", location: "tickets filtered to the reports feature", tools: "issue tracker connection", filters: "Feature tag: reports", check: { verdict: "readable", note: "Sample read returned 12 recent tickets.", checked_at: demoAt(2) }, checkpoint: "2026-11-23T09:00:00Z", last_pass: demoAt(1), items_seen: 14, status: "active", updated_at: demoAt(1) } },
      { id: "so2", value: { miner_id: "x", title: "Reports chat channel", kind: "chat_channel", location: "the team's reports channel", tools: "chat connection", filters: "Last 7 days", check: { verdict: "readable", note: "Sample read returned recent channel history.", checked_at: demoAt(2) }, checkpoint: "2026-11-23T09:00:00Z", last_pass: demoAt(1), items_seen: 9, status: "active", updated_at: demoAt(1) } },
      { id: "so3", value: { miner_id: "x", title: "Usage dashboard", kind: "usage_data", location: "feature usage dashboard", tools: "not connected", check: { verdict: "unavailable", note: "The dashboard tool is not connected in this space; add it later.", checked_at: demoAt(2) }, status: "skipped", updated_at: demoAt(2) } },
    ],
    themes: [
      { id: "th1", value: { miner_id: "x", title: "Exported reports arrive incomplete", summary: "People report that a scheduled export leaves out the last rows or pages. It gets worse at month end, when reports are largest.", status: "tracking", trend: "rising", total: 33, counts: DEMO_COUNTS([3, 4, 4, 6, 7, 9]),
        examples: [{ source: "Support ticket queue", ref: "ticket from Nov 24", note: "A month-end export was missing its final pages." }, { source: "Reports chat channel", ref: "channel thread", note: "Two people compared exports and saw different row counts." }], updated_at: demoAt(1) } },
      { id: "th2", value: { miner_id: "x", title: "Slow first load of large reports", summary: "Reports over a few thousand rows take long to show their first screen, mostly while waiting for the whole report to be prepared.", status: "tracking", trend: "steady", total: 28, counts: DEMO_COUNTS([5, 5, 4, 5, 4, 5]),
        examples: [{ source: "Support ticket queue", ref: "ticket from Nov 18", note: "A large report took minutes before anything appeared." }], updated_at: demoAt(1) } },
      { id: "th3", value: { miner_id: "x", title: "Confusing date-range picker", summary: "New users pick a custom date range and are surprised by which reports it applies to.", status: "proposed", trend: "new", total: 4, counts: DEMO_COUNTS([1, 1, 2]),
        examples: [{ source: "Reports chat channel", ref: "channel question", note: "Someone asked why their range did not cover the report they expected." }], updated_at: demoAt(0) } },
      { id: "th4", value: { miner_id: "x", title: "Scheduled email delivery fails silently", summary: "Subscribers hear nothing when a scheduled email is skipped, so they assume it never ran.", status: "promoted_spec", trend: "rising", total: 19, counts: DEMO_COUNTS([2, 3, 3, 5, 6, 8]),
        examples: [{ source: "Support ticket queue", ref: "ticket from Nov 10", note: "A subscriber waited three weeks for a report that was never sent." }],
        spec: "## Scheduled delivery failures must be visible\\n\\n**Problem.** When a scheduled report email is skipped, subscribers are not told. They assume the report never ran and open tickets.\\n\\n**Proposal.**\\n- Record a delivery outcome for every scheduled run, including skips and their reasons.\\n- Show the outcome next to each schedule, and notify the schedule owner on the first failure.\\n\\n**Evidence.** 19 mentions across the ticket queue and chat channel over six weeks, rising; see the Feedback miner space for the breakdown.", updated_at: demoAt(0) } },
    ],
    tasks: [
      ["t5", "Merge the spec PR for scheduled-delivery failures", "review", "needs_approval", "th4", { ask: "The spec for scheduled-delivery failures is on a branch and its pull request is open and approved. Merge it?", detail: "Theme: scheduled email delivery fails silently." }],
      ["t6", "Pick the next theme to promote", "analyze", "needs_input", null, { ask: "Which theme should be promoted next: a spec, or a Hill climber target?", options: ["Exported reports arrive incomplete", "Slow first load of large reports", "None this week"] }],
      ["t7", "Weekly pass over the readable sources", "mine", "running", null, { detail: "Reading items newer than each source's checkpoint." }],
      ["t1", "Check the named sources", "check_source", "done", null, { result: "Two readable, one unavailable (dashboard tool not connected)." }],
      ["t3", "Draft the spec for scheduled-delivery failures", "draft_spec", "done", "th4", { result: "Spec drafted and a pull request opened for review." }],
    ].map(([id, title, kind, status, hid, extra], i) => ({ id, value: Object.assign({ miner_id: "x", title, kind, status, order: i + 1, updated_at: demoAt(12 - i) }, hid ? { theme_id: hid } : {}, extra) })),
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

  function setLocal(name, doc) { markFresh(fresh, name, doc.id, doc); live[name].set(doc.id, doc); if (name === "miners") invalidatePreStartRetries(live.miners); scheduleRender(); }
  function setDeleted(name, id) { markFresh(fresh, name, id, null); live[name].delete(id); if (name === "miners") { retireObservedTarget(id); invalidatePreStartRetries(live.miners); } scheduleRender(); }

  function applySnapshot(name, items, complete) {
    const map = mergeSnapshot(pagination.mergeKnown, live[name], items, complete, fresh, name, Date.now());
    if (name === "miners") { for (const id of map.keys()) retireObservedTarget(id); invalidatePreStartRetries(map); }
    if (name === "tasks") {
      for (const [id, sent] of sentAnswers) {
        const d = map.get(id);
        if (!d || d.value.response || !NEEDS.includes(d.value.status)) sentAnswers.delete(id);
        else if (taskQuestion(d.value) !== sent.question) questionChanged(id, sent.question);
      }
      for (const [key, pending] of unresolvedAnswers) {
        // Only question-bound answers carry a task; a bare operation ID belongs to another
        // key-protected action (promote, control, mine) and keeps its Retry until reconciled.
        if (!pending || typeof pending !== "object" || !pending.taskId) continue;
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
    }, {
      // Fits the bridge's 240-requests-per-minute budget with the progress watches: the main
      // record stays on the fast poll, other collections poll at 6 s, and continuation walks
      // run at most once a minute (about 168 requests per minute at the worst case; see the
      // template test that computes it).
      intervalMs: index === 0 ? 3000 : 6000,
      limit: 100,
      walkEveryMs: 60000,
      walkDelayMs: index * 300,
    });
  });

  const { act, openAction, lastTracked, reconcileUnresolved } = createActionTools({
    client, actions, tracked, recent, busy, unresolved, unresolvedByKey: unresolvedAnswers, unresolvedTargets, unresolvedRequests, errs, scheduleRender,
    isDisabled: () => ui.demo || ui.preview, hideProgress: () => ui.demo, isProtected: (key) => ["eval", "rev", "go"].includes(key), blockedKey: "reset", openStatuses: OPEN,
    isKeyProtected: (key, name) => ["respond_to_task", "promote_theme", "control_mining", "mine_once"].includes(name), retryBlockedReason: preStartRetryBlock,
    retryUnknownMessage: "Retry to check its outcome before discarding the area.", retryKeyUnknownMessage: "Retry to check its outcome before answering this task again.",
    recoveredMessage: "The earlier request finished. Review the current plan before continuing.", bindingChangedMessage: "The area or plan changed. Review it before continuing.",
    currentTarget: theMiner, bindingFor: preStartBinding, sameBinding: samePreStartBinding,
    sameTarget: (binding) => { const c = theMiner(); return !!c && c.id === binding.targetId && (c.createdAt || null) === binding.createdAt; },
    invalidateRetries: () => invalidatePreStartRetries(live.miners),
    taskQuestion, getTask: (id) => live.tasks.get(id), questionChanged, answerLock, randomId,
    textFields: ACTION_TEXT_FIELDS, paramsBudget: ACTION_PARAMS_BUDGET,
  });

  function preStartBinding(key, c) {
    return recordBinding(c, key === "eval" ? null : c && c.value.plan ? c.value.plan.revision ?? null : null);
  }
  function samePreStartBinding(key, binding, c) {
    return sameRecordBinding(binding, c, key === "eval" ? null : c && c.value.plan ? c.value.plan.revision ?? null : null);
  }
  function invalidatePreStartRetries(miners) {
    const current = newestMiner(miners);
    for (const key of ["eval", "rev", "go"]) {
      const error = errs.get(key);
      if (!error || !error.binding || samePreStartBinding(key, error.binding, current)) continue;
      if (unresolved.has(key)) errs.set(key, { message: "An earlier request belonged to a different area or plan; check its status.", binding: error.binding });
      else errs.delete(key);
    }
  }
  function preStartRetryBlock(key, binding) {
    const c = theMiner();
    const original = binding || (errs.get(key) && errs.get(key).binding);
    if (original && !samePreStartBinding(key, original, c)) return "This request belongs to a different area or plan.";
    if (c && unresolvedTargets.has(key) && unresolvedTargets.get(key) !== c.id) return "This request belongs to a different area.";
    const allowed = key === "eval" ? ["new", "not_feasible"] : ["planned"];
    const evaluationRecovery = key === "eval" && unresolved.has(key) && c && c.value.stage === "planned";
    if (!c || (!allowed.includes(c.value.stage) && !evaluationRecovery)) return "The miner has moved past this step.";
    const names = { eval: "evaluate_sources", rev: "revise_plan", go: "start_mining" };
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
      if (name === "miners") options.id = pending.id;
      return cols[name].create(pending.value, options);
    }, msg);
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
    new: ["Area picked", "accent"], evaluating: ["Checking sources", "accent"],
    planned: ["Plan ready", "warn"], not_feasible: ["Not workable", "crit"], mining: ["Mining", "good"],
    paused: ["Paused", "serious"], done: ["Done", ""],
  };
  const stageBadge = (stage) => badge((STAGE[stage] || [stage])[0], (STAGE[stage] || [])[1]);
  const TASK = {
    todo: ["To do", ""], running: ["Running", "accent"], needs_approval: ["Needs approval", "warn"],
    needs_input: ["Needs input", "warn"], blocked: ["Blocked", "serious"], done: ["Done", "good"],
    failed: ["Failed", "crit"], skipped: ["Skipped", ""],
  };
  const THEME_STATUS = {
    tracking: ["Tracking", "accent"], proposed: ["Proposed", ""], promoted_spec: ["Promoted to spec", "good"],
    promoted_target: ["Promoted to Hill climber", "good"], dismissed: ["Dismissed", ""],
  };
  const TREND = { new: ["New", "accent"], rising: ["Rising", "warn"], steady: ["Steady", ""], falling: ["Falling", "good"] };
  const CHECK_VERDICT = { readable: ["Readable", "good"], unavailable: ["Not readable", "crit"], unverified: ["Not checked", "warn"] };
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
  function newestMiner(miners) {
    let pick = null;
    for (const c of miners.values()) if (!pick || (c.createdAt || "") > (pick.createdAt || "")) pick = c;
    return pick;
  }
  function theMiner() { return newestMiner(store.miners); }
  const mine = (coll, c) => [...store[coll].values()].filter((d) => c && d.value.miner_id === c.id);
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
  // A dismissed theme's questions are retired: they leave "Waiting on you" and cannot be answered.
  function parentDismissed(t) {
    if (!t.value.theme_id) return false;
    const theme = store.themes.get(t.value.theme_id);
    return !!theme && theme.value.status === "dismissed";
  }
  const waiting = (t) => NEEDS.includes(t.value.status) && !t.value.response && !answerOf(t) && !parentDismissed(t);
  const waitingTasks = (c) => mine("tasks", c).filter(waiting).sort((a, b) => NEEDS.indexOf(a.value.status) - NEEDS.indexOf(b.value.status));
  const { needsPanel, tasksCard } = createTaskCards({ h, ui, busy, drafts, field, respondTask,
    refAttrs: (task, title) => refAttrs("tasks", task, title), badge, TASK, NEEDS, md, errLine,
    getTasks: (c) => mine("tasks", c), getRelated: (t) => t.value.theme_id && store.themes.get(t.value.theme_id),
    sentAnswers, waiting, rel, openSessionBtn, detailsBox, questionOf: (task) => taskQuestion(task.value), lockFor: answerLock, answerOf,
    isAnswerLocked: (key, question) => { const pending = unresolvedAnswers.get(key); return !!(pending && pending.question === question); },
  });
  function workingAction() {
    const e = openAction("evaluate_sources"); if (e) return [e, "Checking the named sources and drafting a plan…"];
    const r = openAction("revise_plan"); if (r) return [r, "Revising the plan with your feedback…"];
    const s = openAction("start_mining"); if (s) return [s, "Setting up the mining loop…"];
    return null;
  }
  const planWaiting = (c) => !!c && c.value.stage === "planned" && !workingAction() && !busy.has("go") && !busy.has("rev") && unresolved.size === 0;
  function stats(c) {
    const themes = mine("themes", c);
    const tracking = themes.filter((t) => t.value.status === "tracking");
    const proposed = themes.filter((t) => t.value.status === "proposed");
    const promoted = themes.filter((t) => ["promoted_spec", "promoted_target"].includes(t.value.status));
    const rising = tracking.filter((t) => t.value.trend === "rising");
    const activeSources = mine("sources", c).filter((s) => s.value.status === "active");
    const unreadable = mine("sources", c).filter((s) => s.value.check && s.value.check.verdict === "unavailable");
    const itemsLastPass = activeSources.reduce((sum, s) => sum + (isNum(s.value.items_seen) ? s.value.items_seen : 0), 0);
    const plan = (c && c.value.plan) || {};
    const cadenceText = cadenceLabel(isNum(plan.cadence_s) ? plan.cadence_s : null);
    const lastPass = activeSources.map((s) => s.value.last_pass).filter(Boolean).sort().slice(-1)[0] || null;
    return { themes, tracking, proposed, promoted, rising, activeSources, unreadable, sourcesTotal: mine("sources", c).length, itemsLastPass, cadenceText, lastPass };
  }

  // ---------- chrome ----------
  function renderConn() {
    const states = COLLS.map((n) => conn[n]);
    const status = document.getElementById("conn");
    if (!status) return;
    status.textContent = states.includes("reconnecting") ? "Reconnecting…" : states.includes("stale") ? "Offline, showing last data" : states.includes("loading") ? "Loading…" : "";
  }
  function renderTop() {
    const c = theMiner();
    document.getElementById("crumb").textContent = c ? c.value.title : "";
    const n = c ? waitingTasks(c).length : 0;
    const plan = planWaiting(c);
    const node = document.getElementById("needs-top");
    if (!n && !plan) { node.replaceChildren(); return; }
    const text = plan && !n ? "⚑ Plan waiting for your go" : "⚑ " + (n + (plan ? 1 : 0)) + " waiting on you";
    node.replaceChildren(h("button", { type: "button", class: "needs-pill", title: "Show what's waiting for your approval or input",
      onclick: () => { const t = document.querySelector(".attn-target"); if (t && t.scrollIntoView) t.scrollIntoView({ behavior: "smooth", block: "start" }); } }, text));
  }
  // The kit's pill class lives in the task helpers' styling; keep one here too.
  const pillStyle = document.createElement("style");
  pillStyle.textContent = '.needs-pill { display: inline-flex; align-items: center; gap: 6px; background: var(--warn-bg); color: var(--warn-ink); border: 1px solid var(--warn); border-radius: 999px; padding: 3px 10px; font-weight: 600; font-size: 12px; } .needs-pill:hover { cursor: pointer; }';
  document.head.appendChild(pillStyle);
  const scrollPage = (top) => { if (typeof window.scrollTo === "function") window.scrollTo(0, top); };
  function setDemo(on) { ui.demo = on; store = on ? demo : live; ui.confirm = null; scheduleRender(); scrollPage(0); }
  const demoBanner = () => h("div", { class: "notice demo", role: "note" }, h("span", {}, h("strong", {}, "Example miner. "), "Made-up data showing what a running miner looks like. Buttons are off here."),
    h("button", { type: "button", class: "small", onclick: () => setDemo(false) }, "← Back to picking an area"));

  function render() {
    const active = document.activeElement;
    const focus = active && active.id ? { id: active.id, s: active.selectionStart, e: active.selectionEnd } : null;
    const main = document.getElementById("main");
    if (!main) return;
    const scrollY = window.scrollY || 0;
    let content;
    if (!ui.demo && !loaded.__first) content = [h("p", { class: "muted" }, h("span", { class: "spinner" }), " Loading…")];
    else {
      const c = theMiner();
      content = [ui.demo ? demoBanner() : null, c ? renderMiner(c) : renderPick()];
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
    const map = { new: 1, evaluating: 1, not_feasible: 1, planned: 2, mining: 3, paused: 3, done: 3 };
    const idx = stage ? (map[stage] === undefined ? 1 : map[stage]) : 0;
    const names = ["Area", "Sources", "Plan", "Mining"];
    return h("div", { class: "stepper", role: "list" }, names.map((n, i) => {
      let cls = "step", mark = "";
      if (i < idx || (stage === "done" && i === 3)) { cls += " done"; mark = " ✓"; }
      else if (i === idx) { if (stage === "not_feasible") { cls += " failed"; mark = " ✕"; } else cls += " current"; }
      return h("div", { class: cls, role: "listitem", "aria-current": i === idx ? "step" : null }, (i + 1) + " · " + n + mark);
    }));
  }

  // ---------- step 1: pick the area ----------
  function renderPick() {
    return [
      h("div", {},
        h("h2", {}, "What should we listen to?"),
        h("p", { class: "sub" }, "This Feedback miner watches one product area. Name it and the sources it should read; the agent checks that each source is readable through the tools connected here, plans the pass with you, and runs it on a schedule once you say go. For another area later, create another Feedback miner from the template.")),
      stepper(null),
      h("section", { class: "grid2" }, scanCard(), ownCard()),
      errLine("reset"), suggestionsSection(),
      h("p", { class: "muted small-text", style: "margin-top:20px" }, "Not sure what a miner looks like? ",
        h("button", { type: "button", class: "link small-text", onclick: () => setDemo(true) }, "See an example miner")),
    ];
  }
  function scanCard() {
    const open = openAction("scan_sessions");
    const last = lastTracked("scan_sessions");
    const hint = () => (drafts["scan-hint"] || "").trim();
    const go = () => act("scan", "scan_sessions", hint() ? { hint: hint() } : {});
    return h("div", { class: "card stack" },
      h("h3", {}, "Suggest from my recent sessions"),
      h("p", { class: "sub small-text" }, "The agent reads your recent sessions and proposes product areas worth listening to, with the feedback sources that could back them: a support ticket queue, an issue tracker, a chat channel, or usage data."),
      h("p", { class: "muted small-text" }, "People with access to this space can see the suggestions and the session details they cite."),
      field("scan-hint", { placeholder: "Optional focus, e.g. “feedback about the reports feature”", maxlength: 500, "data-omnigent-requires": "action", onEnter: go }),
      h("div", { class: "row" }, h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: !!open || busy.has("scan"), onclick: go },
        open ? "Scanning…" : busy.has("scan") ? "Requesting…" : store.suggestions.size ? "Scan again" : "Scan recent sessions")),
      errLine("scan"),
      actionStatus(open || last, { open: "Reading your recent sessions…" }));
  }
  function ownCard() {
    return h("div", { class: "card stack" },
      h("h3", {}, "…or name the area yourself"),
      h("p", { class: "sub small-text" }, "Say what to listen to and where the feedback lives. The agent checks each source is readable, then drafts a plan."),
      field("own-title", { placeholder: "e.g. Feedback about the reports feature", maxlength: 200, "data-omnigent-requires": "write", onEnter: () => pick(null) }),
      field("own-desc", { multiline: true, rows: 3, maxlength: 4000, placeholder: "The sources to read (optional): which ticket queue, issue tracker, chat channels or dashboards, and any filters. Or leave empty and the agent proposes sources.", "data-omnigent-requires": "write" }),
      h("div", { class: "row" }, h("button", { type: "button", class: "primary", "data-omnigent-requires": "write", disabled: busy.has("own") || [...busy].some((k) => k.startsWith("pick:")) || targetCreatePending() || suggestionRecoveryBusy(), onclick: () => pick(null) }, busy.has("own") ? "Starting…" : "Mine this area")),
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
        if ((s.sources_hint || []).length) value.sources_hint = s.sources_hint.slice(0, 8);
        if ((s.evidence || []).length) value.evidence = s.evidence.slice(0, 20);
      } else if (!value) {
        const title = (drafts["own-title"] || "").trim();
        if (!title) throw new Error("Name the area first.");
        value = { title, stage: "new", source: "user", updated_at: nowIso() };
        const desc = (drafts["own-desc"] || "").trim();
        if (desc) value.description = desc;
      }
      if (!pendingCreates[key]) pendingCreates[key] = { value: JSON.parse(JSON.stringify(value)), id: randomId("pick") };
      value = pendingCreates[key].value;
      const doc = await createPending("miners", key);
      if (!doc) return;
      setLocal("miners", doc);
      if (!sugg) {
        if ((drafts["own-title"] || "").trim() === value.title) drafts["own-title"] = "";
        if ((drafts["own-desc"] || "").trim() === (value.description || "")) drafts["own-desc"] = "";
      }
      // Request right away: the host accepts an action only shortly after the click.
      if (canAct() && !(await act("eval", "evaluate_sources", { miner_id: doc.id }, undefined, undefined, false, undefined, preStartBinding("eval", doc)))) {
        const e = errs.get("eval");
        if (e && e.gate) errs.set("eval", { message: "Click “Check the sources” to start." });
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
  async function hasMiner() {
    let cursor = null;
    const seen = new Set();
    for (let pages = 0; pages < 10; pages++) {
      const page = await cols.miners.list(cursor ? { limit: 1, cursor } : { limit: 1 });
      if ((page.items || []).length) return true;
      if (!page.nextCursor) return false;
      if (seen.has(page.nextCursor)) throw new Error("Could not verify whether an area exists. Try again.");
      seen.add(page.nextCursor); cursor = page.nextCursor;
    }
    throw new Error("Could not verify whether an area exists. Try again.");
  }
  function suggestionCard(s) {
    const v = s.value, key = "pick:" + s.id, dkey = "dis:" + s.id;
    const picking = busy.has("own") || [...busy].some((k) => k.startsWith("pick:")) || targetCreatePending() || suggestionRecoveryBusy();
    const tried = v.status === "not_feasible", picked = v.status === "picked";
    const offerKey = "offer:" + s.id;
    const offerAgain = () => {
      if (targetCreatePending() || suggestionRecoveryBusy() || busy.has("own") || [...busy].some((key) => key.startsWith("pick:"))) return;
      return run(offerKey, async () => {
        if (await hasMiner()) throw new Error("An area already exists; reopen it before changing this suggestion.");
        if (targetCreatePending() || busy.has("own") || [...busy].some((key) => key.startsWith("pick:"))) throw new Error("Wait for the area request to finish first.");
        await mutate("suggestions", s.id, (x) => { if (x.status !== "picked") return null; x.status = "saved"; x.updated_at = nowIso(); return x; });
      });
    };
    return h("div", Object.assign({ class: "card sugg" + (tried ? " tried" : "") }, refAttrs("suggestions", s, v.title)),
      h("div", { class: "row" }, tried ? badge("Not workable last time", "crit") : picked ? badge("Previously picked", "warn") : v.status === "saved" ? badge("Saved", "accent") : badge("Suggested", "accent")),
      h("div", { class: "t" }, v.title),
      v.description ? inlineMd(v.description) : null,
      (v.sources_hint || []).length ? h("div", { class: "small-text sub" }, "Sources: " + v.sources_hint.join(", ")) : null,
      (v.evidence || []).slice(0, 3).map((e) => h("div", { class: "row small-text muted", style: "flex-wrap:nowrap" },
        h("span", {}, "↳ " + e.title + (e.note ? ": " + e.note : "")), openSessionBtn(e.session_id, "Open"))),
      h("div", { class: "row actions" },
        picked ? h("button", { type: "button", "data-omnigent-requires": "write", disabled: picking || busy.has("reset") || busy.has(offerKey), onclick: offerAgain }, busy.has(offerKey) ? "Restoring…" : "Offer again") : h("button", { type: "button", class: tried ? "" : "primary", "data-omnigent-requires": "write", disabled: picking || busy.has(dkey), onclick: () => pick(s) }, busy.has(key) ? "Starting…" : tried ? "Try again" : "Mine this"),
        picked ? null : h("button", { type: "button", "data-omnigent-requires": "write", disabled: picking || busy.has(dkey), onclick: () => run(dkey, () => mutate("suggestions", s.id, (x) => { x.status = "dismissed"; x.updated_at = nowIso(); return x; })) }, busy.has(dkey) ? "Dismissing…" : "Dismiss")),
      errLine(key), errLine(dkey), errLine(offerKey));
  }
  function otherSuggestions() {
    if (ui.demo) return null;
    const rest = [...store.suggestions.values()].filter((s) => ["open", "saved"].includes(s.value.status || "open")).sort(byCreated);
    if (!rest.length) return null;
    return h("div", { style: "margin-top:14px" }, detailsBox("others", "Other suggestions from the scan (" + rest.length + ")", [
      h("p", { class: "sub small-text" }, "This Feedback miner watches one area. To mine one of these, create another Feedback miner from the template and enter it there as your own area."),
      rest.map((s) => h("div", Object.assign({ class: "item" }, refAttrs("suggestions", s, s.value.title)),
        h("div", { class: "t" }, s.value.title), s.value.description ? inlineMd(s.value.description, "sub small-text") : null)),
    ]));
  }

  // ---------- the miner ----------
  function renderMiner(c) {
    const v = c.value;
    const running = ["mining", "paused", "done"].includes(v.stage);
    return [
      h("div", refAttrs("miners", c, v.title),
        h("div", { class: "row" }, stageBadge(v.stage),
          h("span", { class: "muted small-text" }, v.source === "suggested" ? "Suggested from your sessions" : "Your area"),
          v.updated_at ? h("span", { class: "muted small-text" }, "· updated " + rel(v.updated_at)) : null),
        h("h2", { style: "margin-top:6px" }, v.title),
        v.description ? md(v.description, "sub") : null),
      stepper(v.stage),
      running ? renderMining(c) : renderPre(c),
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
    const verdict = { feasible: ["good", "✓", "Workable"], caveats: ["warn", "!", "Workable, with caveats"], not_feasible: ["crit", "✕", "Not workable right now"] }[f.verdict] || ["warn", "?", "Undecided"];
    const iconFor = (s) => h("span", { class: "icon " + s, "aria-hidden": "true" }, s === "pass" ? "✓" : s === "warn" ? "!" : "✕");
    const body = [
      h("div", { class: "verdict " + verdict[0] }, h("span", { class: "icon " + (verdict[0] === "good" ? "pass" : verdict[0] === "warn" ? "warn" : "fail") }, verdict[1]), verdict[2]),
      h("ul", { class: "checks" },
        (f.checks || []).map((ck) => h("li", {}, iconFor(ck.status), h("div", {}, h("div", { class: "t" }, ck.label), ck.note ? h("div", { class: "sub small-text" }, ck.note) : null)))),
      (f.reasons || []).length ? [h("h4", {}, f.verdict === "not_feasible" ? "Why not" : "Notes"), h("ul", { class: "small-text" }, f.reasons.map((r) => h("li", {}, r)))] : null,
      (f.unblockers || []).length ? [h("h4", {}, "What would make it workable"), h("ul", { class: "small-text" }, f.unblockers.map((r) => h("li", {}, r)))] : null,
    ];
    if (collapsed) return detailsBox("feas", "Source check", body);
    return h("div", { class: "card" }, h("h3", {}, "Source check"), body);
  }
  function cadenceLabel(seconds) {
    if (!isNum(seconds)) return null;
    if (seconds >= 604800 && seconds % 604800 === 0) return seconds === 604800 ? "Every week" : "Every " + seconds / 604800 + " weeks";
    if (seconds >= 86400 && seconds % 86400 === 0) return seconds === 86400 ? "Every day" : "Every " + seconds / 86400 + " days";
    if (seconds >= 3600 && seconds % 3600 === 0) return seconds === 3600 ? "Every hour" : "Every " + seconds / 3600 + " hours";
    return "Every " + Math.round(seconds / 60) + " min";
  }
  function planBody(v) {
    const p = v.plan || {};
    return [
      p.summary ? h("p", { class: "t" }, p.summary) : null,
      p.markdown ? md(p.markdown) : null,
      isNum(p.cadence_s) ? [h("h4", {}, "Cadence"), h("p", { class: "small-text" }, (cadenceLabel(p.cadence_s) || "Every " + p.cadence_s + " seconds") + ". The server keeps timers only for top-level sessions and refuses intervals under 120 or over 1,000,000 seconds.")] : null,
      isNum(p.max_themes) ? [h("h4", {}, "Theme cap"), h("p", { class: "small-text" }, "At most " + p.max_themes + " tracked themes at a time.")] : null,
      (p.filters || []).length ? [h("h4", {}, "Filters"), h("ul", { class: "small-text" }, p.filters.map((s) => h("li", {}, s)))] : null,
    ];
  }
  // The action already carries the full answer; fit its saved copy within the guard budget.
  function fitFeedback(value, entry) { fitTextList(value, "feedback", entry, 50, RECORD_BUDGET, "The miner has no room for this note."); }
  function fitResponse(value) { fitTextToBytes(value, value.response, "text", RECORD_BUDGET, "The task has no room to save this answer."); }
  // Runs after the action request went out, so a failure here retries the note only.
  async function addFeedback(c, text, kind, draftId) {
    return saveTextEntry({ text, draftId, drafts, canWrite: client.can("write"), run, key: "fb",
      errorPrefix: "Sent to the agent, but saving the note failed: ", save: () => mutate("miners", c.id, (v) => {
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
  function changeAreaControl(c) {
    if (ui.confirm === "reset") return confirm("Discard this area" + (c.value.plan ? " and its plan" : "") + "?", "Discard", () => resetArea(c), discardBlocked());
    return h("button", { type: "button", "data-omnigent-requires": "write", disabled: discardBlocked(),
      onclick: () => { ui.confirm = "reset"; scheduleRender(); } }, busy.has("reset") ? "Discarding…" : "Pick a different area");
  }
  function resetArea(c) {
    if (discardBlocked()) return;
    let attempted = false;
    let status = c.value.stage === "not_feasible" ? "not_feasible" : "saved";
    return run("reset", async () => {
      const cur = await cols.miners.get(c.id);
      if (cur) {
        if (!["new", "planned", "not_feasible"].includes(cur.value.stage)) throw new Error("This miner has already started or is being checked; it cannot be discarded.");
        status = cur.value.stage === "not_feasible" ? "not_feasible" : "saved";
        attempted = true;
        await cols.miners.delete(c.id, { ifVersion: cur.version });
      } else if (!attempted) throw new Error("This area was already deleted.");
      setDeleted("miners", c.id);
      if (await hasMiner()) throw new Error("Another area exists; its suggestions were left alone.");
      for (const s of [...live.suggestions.values()]) {
        if (s.value.status !== "picked") continue;
        await mutate("suggestions", s.id, (x) => { if (x.status !== "picked") return null; x.status = status; x.updated_at = nowIso(); return x; });
      }
    });
  }
  function renderPre(c) {
    const v = c.value, out = [];
    const working = workingAction();
    const last = lastTracked("evaluate_sources", "revise_plan", "start_mining");
    if (working) out.push(h("div", { class: "card" }, actionStatus(working[0], { open: working[1] })));
    else if (v.stage === "evaluating") out.push(h("div", { class: "card row sub" }, h("span", { class: "spinner" }), "The agent is checking the named sources…"));
    else if (last && last.status !== "done") out.push(h("div", { class: "card" }, actionStatus(last)));
    out.push(errLine("eval"), errLine("rev"), errLine("go"));
    out.push(mine("tasks", c).filter((t) => !waiting(t)).map((t) => [errLine("resp:" + t.id), errLine("resp:" + t.id + ":a")]));
    const needs = waitingTasks(c);
    if (needs.length) out.push(needsPanel(needs));

    if (v.stage === "new" && !working) {
      const ctxId = "ctx-eval";
      const go = () => act("eval", "evaluate_sources", (drafts[ctxId] || "").trim() ? { miner_id: c.id, context: drafts[ctxId].trim() } : { miner_id: c.id }, undefined, undefined, false, undefined, preStartBinding("eval", c));
      out.push(h("div", { class: "card stack attn-soft" },
        h("h3", {}, "Next: check the sources"),
        h("p", { class: "sub small-text" }, "The agent checks that each named source is readable through the tools connected to this space and does a small sample read of each. Then it drafts the pass plan, or explains which sources it could not reach."),
        field(ctxId, { multiline: true, rows: 2, placeholder: "Anything it should know? Exact queue, project, channel or dashboard names, filters (optional)", "data-omnigent-requires": "action" }),
        h("div", { class: "row" },
          h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: busy.has("eval") || busy.has("reset") || unresolved.size > 0, onclick: go }, busy.has("eval") ? "Requesting…" : "Check the sources"),
          changeAreaControl(c)),
        errLine("reset")));
    }
    out.push(evidenceCard(v));

    if (v.stage === "planned") {
      const fbId = "fb-plan";
      const busyAny = !!working || busy.has("fb") || busy.has("rev") || busy.has("go") || busy.has("reset") || unresolved.size > 0;
      const revise = async () => {
        const text = (drafts[fbId] || "").trim();
        if (!text) { errs.set("rev", { message: "Write some feedback first, or press Go." }); scheduleRender(); return; }
        const params = { feedback: text, miner_id: c.id };
        if (v.plan && isNum(v.plan.revision)) params.plan_revision = v.plan.revision;
        await act("rev", "revise_plan", params, undefined, () => addFeedback(c, text, "feedback", fbId), false, undefined, preStartBinding("rev", c));
      };
      const go = async () => {
        const text = (drafts[fbId] || "").trim();
        const params = { miner_id: c.id };
        if (v.plan && isNum(v.plan.revision)) params.plan_revision = v.plan.revision;
        if (text) params.note = text;
        await act("go", "start_mining", params, undefined, () => addFeedback(c, text || "Go", "go", fbId), false, undefined, preStartBinding("go", c));
      };
      out.push(h("div", { class: "card" + (working ? "" : " attn-soft attn-target") },
        h("div", { class: "row", style: "justify-content:space-between" }, h("h3", {}, "Plan" + (v.plan && v.plan.revision ? " · revision " + v.plan.revision : "")), working || unresolved.size ? null : badge("Waiting for your go", "warn")),
        planBody(v),
        sourcesCard(c, true),
        h("h4", {}, "Your call"),
        field(fbId, { multiline: true, rows: 3, placeholder: "Feedback on the plan: change the sources, filters, cadence, theme cap… (or leave empty and press Go)", "data-omnigent-requires": "action" }),
        h("div", { class: "row", style: "margin-top:8px" },
          h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: busyAny, onclick: go }, busy.has("go") ? "Starting…" : "Go: start mining"),
          h("button", { type: "button", "data-omnigent-requires": "action", disabled: busyAny, onclick: revise }, busy.has("rev") ? "Sending…" : "Revise plan with feedback"),
          changeAreaControl(c)),
        errLine("fb"), errLine("reset")));
    }
    out.push(conversationCard(h, ui.open, scheduleRender, rel, c.id, c.value.feedback, false));
    out.push(h("div", { class: "grid2" }, feasibilityCard(v), planDetailsCard(v)));
    if (v.stage === "not_feasible") {
      const ctxId = "ctx-reeval";
      const reeval = async () => {
        const text = (drafts[ctxId] || "").trim();
        await act("eval", "evaluate_sources", text ? { miner_id: c.id, context: text } : { miner_id: c.id }, undefined, () => text ? addFeedback(c, text, "context", ctxId) : null, false, undefined, preStartBinding("eval", c));
      };
      out.push(h("div", { class: "card stack", style: "margin-top:14px" },
        h("h3", {}, "Think it can work?"),
        h("p", { class: "sub small-text" }, "Add what the agent missed, such as the exact queue or channel name, or a tool that should be connected here, and it checks again. Or pick a different area for this miner."),
        field(ctxId, { multiline: true, rows: 2, placeholder: "e.g. The tickets live in the support project; the channel is #reports-feedback", "data-omnigent-requires": "action" }),
        h("div", { class: "row" },
          h("button", { type: "button", "data-omnigent-requires": "action", disabled: !!working || busy.has("eval") || busy.has("reset") || unresolved.size > 0, onclick: reeval }, "Re-check"),
          changeAreaControl(c)),
        errLine("fb"), errLine("reset")));
    }
    return out;
  }
  function planDetailsCard(v) {
    if (!v.plan) return null;
    return detailsBox("plan-details", "Plan details", planBody(v), "");
  }

  // ----- mining view -----
  function renderMining(c) {
    const v = c.value, out = [];
    const ctl = openAction("control_mining");
    const start = openAction("start_mining");
    const once = openAction("mine_once");
    const control = (command) => act("ctl", "control_mining", { command });
    const ctlBusy = !!ctl || busy.has("ctl") || busy.has("mine") || unresolvedAnswers.has("ctl") || unresolvedAnswers.has("mine");
    const copied = !!v.owner_space_id && v.owner_space_id !== client.context.app.id;
    const buttons = [];
    if (v.stage === "mining") buttons.push(h("button", { type: "button", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => control("pause") }, "Pause"));
    if (v.stage === "paused" || (copied && v.stage === "mining")) buttons.push(h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => control("resume") }, "Resume"));
    if (v.stage !== "done") buttons.push(ui.confirm === "stop"
      ? confirm("Stop the miner and wrap up?", "Stop", () => control("stop"), ctlBusy)
      : h("button", { type: "button", class: "danger", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => { ui.confirm = "stop"; scheduleRender(); } }, "Stop"));
    if (v.stage === "done") buttons.push(h("button", { type: "button", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => control("resume") }, "Mine further"));
    if (v.stage === "mining" && !copied) buttons.push(h("button", { type: "button", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => act("mine", "mine_once", {}) }, once ? "Passing…" : "Run a pass now"));
    out.push(h("div", { class: "row", style: "margin-bottom:12px" }, buttons,
      ctl || start || once ? actionStatus(ctl || start || once, { open: ctl ? "Updating the miner…" : start ? "Setting up the mining loop…" : "Running one pass…" }) : null,
      v.status_note ? h("span", { class: "sub small-text" }, v.status_note) : null));
    out.push(errLine("ctl"), errLine("mine"), errLine("fb"), errLine("eval"), errLine("rev"), errLine("go"));
    if (copied) out.push(h("div", { class: "notice" }, "Copied from another space. Resume continues the miner here."));
    out.push(mine("tasks", c).filter((t) => !waiting(t)).map((t) => errLine("resp:" + t.id + ":a")));
    if (v.stage === "done") out.push(h("div", { class: "notice" }, "This miner is finished. “Mine further” continues it with the same sources; for a different area, create another Feedback miner from the template."));

    const needs = waitingTasks(c);
    if (needs.length) out.push(needsPanel(needs));

    out.push(tiles(stats(c)));
    out.push(sourcesCard(c, false));
    out.push(themesSection(c));
    out.push(h("div", { class: "grid2", style: "margin-bottom:14px" }, tasksCard(c), wrapConversation(c)));
    out.push(h("div", { style: (v.feedback || []).length ? "" : "margin-top:14px" },
      detailsBox("plan", "Plan" + (v.plan && v.plan.revision ? " · revision " + v.plan.revision : ""), [planBody(v)]),
      feasibilityCard(v, true), evidenceCard(v)));
    return out;
  }
  function wrapConversation(c) {
    const card = conversationCard(h, ui.open, scheduleRender, rel, c.id, c.value.feedback, true);
    return card || h("div", {});
  }
  function tiles(st) {
    const tile = (label, value, note) => h("div", { class: "tile" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value), note ? h("div", { class: "note" }, note) : null);
    return h("div", { class: "tiles" },
      tile("Tracked themes", String(st.tracking.length), st.proposed.length + " proposed · " + st.promoted.length + " promoted"),
      tile("Rising", String(st.rising.length), st.rising.length ? st.rising.slice(0, 2).map((t) => t.value.title).join(", ") : "No theme is rising"),
      tile("Items last pass", isNum(st.itemsLastPass) ? fmt(st.itemsLastPass) : "—", st.lastPass ? "Last pass " + rel(st.lastPass) : "No pass yet"),
      tile("Cadence", st.cadenceText || "—", st.activeSources.length + " of " + st.sourcesTotal + " sources active"));
  }
  function sourcesCard(c, collapsed) {
    const sources = mine("sources", c);
    if (!sources.length) return collapsed ? null : h("div", { class: "card" }, h("h3", {}, "Sources"), h("p", { class: "muted" }, "No sources yet. They appear once the agent checks the named sources."));
    const body = sources.map((s) => {
      const v = s.value;
      const check = v.check || {};
      const cv = CHECK_VERDICT[check.verdict] || CHECK_VERDICT.unverified;
      return h("div", Object.assign({ class: "item" }, refAttrs("sources", s, v.title)),
        h("div", { class: "row" }, badge(cv[0], cv[1]), h("span", { class: "t" }, v.title), badge(v.kind.replace(/_/g, " ")),
          v.status === "skipped" ? badge("Skipped", "") : null),
        v.location ? h("div", { class: "sub small-text" }, v.location) : null,
        check.note ? h("div", { class: "small-text", style: "margin-top:2px" }, check.note) : null,
        h("div", { class: "muted small-text", style: "margin-top:2px" },
          v.checkpoint ? "Resumes from its checkpoint after each pass." : "No checkpoint yet.",
          v.last_pass ? " · last pass " + rel(v.last_pass) : "",
          isNum(v.items_seen) ? " · " + fmt(v.items_seen) + " items last pass" : ""));
    });
    if (collapsed) return detailsBox("sources", "Sources (" + sources.length + ")", body, "");
    return h("div", { class: "card" }, h("h3", {}, "Sources"), body);
  }

  // ---------- themes ----------
  function themesSection(c) {
    const st = stats(c);
    const cap = c.value.plan && isNum(c.value.plan.max_themes) ? c.value.plan.max_themes : 24;
    const open = st.tracking.concat(st.proposed);
    const promoted = st.promoted;
    const dismissed = st.themes.filter((t) => t.value.status === "dismissed");
    const addKey = "theme:" + c.id;
    const add = () => {
      if (pendingCreates[addKey]) return;
      return run("addtheme", async () => {
        if (!pendingCreates[addKey]) {
          const title = (drafts["theme-new"] || "").trim();
          if (!title) throw new Error("Name the theme first.");
          pendingCreates[addKey] = { value: { miner_id: c.id, title, status: "proposed", updated_at: nowIso() }, id: randomId("theme") };
        }
        const pending = pendingCreates[addKey];
        const doc = await createPending("themes", addKey);
        setLocal("themes", doc);
        if ((drafts["theme-new"] || "").trim() === pending.value.title) drafts["theme-new"] = "";
      });
    };
    return [
      h("div", { class: "group-title" }, "Themes · " + st.tracking.length + " tracked of cap " + cap + (st.proposed.length ? " · " + st.proposed.length + " proposed" : "") + (dismissed.length ? " · " + dismissed.length + " dismissed" : "")),
      open.length ? h("div", { class: "theme-grid" }, open.map((t) => themeCard(c, t))) : h("div", { class: "card" }, h("p", { class: "muted" }, "No themes yet. The first pass fills this in.")),
      h("div", { class: "row", style: "margin-top:10px;flex-wrap:nowrap" },
        field("theme-new", { placeholder: "A theme to watch from the start", maxlength: 300, "data-omnigent-requires": "write", onEnter: add }),
        h("button", { type: "button", "data-omnigent-requires": "write", disabled: busy.has("addtheme") || !!pendingCreates[addKey], onclick: add }, busy.has("addtheme") ? "Adding…" : "Add")),
      errLine("addtheme"),
      promoted.length ? h("div", { style: "margin-top:14px" }, detailsBox("promoted", "Promoted (" + promoted.length + ")", promoted.map((t) => themeCard(c, t)))) : null,
      dismissed ? h("div", { style: "margin-top:14px" }, detailsBox("dismissed", "Dismissed (" + dismissed.length + ")", dismissed.map((t) => themeCard(c, t)))) : null,
    ];
  }
  function themeCard(c, t) {
    const v = t.value;
    const sx = THEME_STATUS[v.status] || [v.status, ""];
    const tx = TREND[v.trend] || null;
    const counts = (v.counts || []).filter((p) => isNum(p.value));
    const latest = counts.length ? counts[counts.length - 1].value : null;
    const dkey = "dis:" + t.id;
    const promoting = () => busy.has("promo:" + t.id) || unresolvedAnswers.has("promo:" + t.id) || !!openAction("promote_theme");
    return h("div", Object.assign({ class: "card theme-card" + (v.status === "dismissed" ? " tried" : "") }, refAttrs("themes", t, v.title)),
      h("div", { class: "row" }, badge(sx[0], sx[1]), tx ? badge(tx[0], tx[1]) : null,
        v.updated_at ? h("span", { class: "muted small-text", style: "margin-left:auto" }, rel(v.updated_at)) : null),
      h("div", { class: "t" }, v.title),
      v.summary ? inlineMd(v.summary) : null,
      counts.length ? h("div", { class: "chart-box", "data-theme-chart": t.id, role: "img",
        "aria-label": v.title + ": " + counts.length + " periods, latest " + fmt(latest) + " mentions" }) : null,
      counts.length ? h("div", { class: "muted small-text" }, fmt(latest) + " last period · " + fmt(v.total) + " total") : null,
      (v.examples || []).slice(0, 3).map((e) => h("div", { class: "row small-text muted", style: "flex-wrap:nowrap" },
        h("span", {}, "↳ " + e.source + (e.ref ? " (" + e.ref + ")" : "") + (e.note ? ": " + e.note : "")))),
      v.spec ? h("div", { style: "margin-top:4px" }, detailsBox("spec-" + t.id, "Spec draft", md(v.spec, "small-text"), "")) : null,
      v.target ? h("div", { style: "margin-top:4px" }, detailsBox("target-" + t.id, "Hill climber target", md(v.target, "small-text"), "")) : null,
      errLine("promo:" + t.id),
      h("div", { class: "row actions" },
        v.status === "dismissed" ? null : h("button", { type: "button", class: "small", "data-omnigent-requires": "action", disabled: promoting(), onclick: () => act("promo:" + t.id, "promote_theme", { theme_id: t.id, mode: "spec" }) }, promoting() ? "Drafting…" : "Draft spec"),
        v.status === "dismissed" ? null : h("button", { type: "button", class: "small", "data-omnigent-requires": "action", disabled: promoting(), onclick: () => act("promo:" + t.id, "promote_theme", { theme_id: t.id, mode: "target" }) }, "Hill climber target"),
        v.status === "dismissed"
          ? h("button", { type: "button", class: "small", "data-omnigent-requires": "write", disabled: busy.has(dkey) || promoting(), onclick: () => run(dkey, () => mutate("themes", t.id, (x) => { x.status = "tracking"; x.updated_at = nowIso(); return x; })) }, busy.has(dkey) ? "Restoring…" : "Track again")
          : (() => {
              // Dismissal waits until the theme's own questions are answered or retired.
              const linked = [...live.tasks.values()].filter((x) => x.value.theme_id === t.id && NEEDS.includes(x.value.status) && !x.value.response && !answerOf(x));
              const blocked = linked.length > 0;
              const title = blocked ? "Answer this theme's " + linked.length + " waiting question" + (linked.length === 1 ? "" : "s") + " first" : null;
              return h("button", { type: "button", class: "small", "data-omnigent-requires": "write", title, disabled: busy.has(dkey) || promoting() || blocked, onclick: () => run(dkey, () => mutate("themes", t.id, (x) => { if (x.status === "dismissed") return null; x.status = "dismissed"; x.updated_at = nowIso(); return x; })) }, busy.has(dkey) ? "Dismissing…" : "Dismiss");
            })()),
      errLine(dkey));
  }
  function drawCharts() {
    for (const box of document.querySelectorAll("[data-theme-chart]")) drawChart(box);
  }
  function drawChart(box) {
    const t = store.themes.get(box.dataset.themeChart);
    if (!t) return;
    const counts = (t.value.counts || []).filter((p) => isNum(p.value));
    if (!counts.length) return;
    const W = Math.max(240, box.clientWidth || 320), H = 110;
    const m = { l: 34, r: 6, t: 8, b: 18 };
    const pw = W - m.l - m.r, ph = H - m.t - m.b;
    const values = counts.map((p) => p.value);
    // Bars start at zero and share the kit's bounded scale, so proportions stay honest
    // even when the largest value needs it.
    const { lo, hi, scale } = chartHelpers.metricChartBounds([0].concat(values));
    const ticks = chartHelpers.niceTicks(lo, hi, 3).filter((x) => x >= lo && x <= hi && isNum(x * scale));
    const bw = pw / counts.length;
    const y = (val) => m.t + ph - ((val / scale - lo) / (hi - lo || 1)) * ph;
    const zero = y(0);
    let svg = '<svg width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + " " + H + '">';
    for (const tick of ticks) {
      svg += '<line x1="' + m.l + '" x2="' + (W - m.r) + '" y1="' + y(tick) + '" y2="' + y(tick) + '" stroke="var(--grid)" stroke-width="1"/>';
      svg += '<text x="' + (m.l - 5) + '" y="' + (y(tick) + 4) + '" text-anchor="end" font-size="10" fill="var(--text-2)">' + esc(fmt(tick * scale)) + "</text>";
    }
    counts.forEach((p, i) => {
      const x0 = m.l + i * bw + Math.min(6, bw * 0.15);
      const width = Math.max(2, bw - Math.min(12, bw * 0.3));
      const top = Math.min(zero, y(p.value));
      svg += '<rect x="' + x0 + '" y="' + top + '" width="' + width + '" height="' + Math.max(1.5, Math.abs(zero - y(p.value))) + '" rx="2" fill="var(--series-1)"/>';
    });
    const labelIdx = counts.length <= 2 ? counts.map((_, i) => i) : [0, Math.round((counts.length - 1) / 2), counts.length - 1];
    for (const i of [...new Set(labelIdx)]) {
      svg += '<text x="' + (m.l + i * bw + bw / 2) + '" y="' + (H - 5) + '" text-anchor="middle" font-size="10" fill="var(--text-2)">' + esc((counts[i].period || when(counts[i].at)).slice(0, 10)) + "</text>";
    }
    svg += "</svg>";
    box.innerHTML = svg;
  }
  let lastW = 0;
  if (typeof ResizeObserver === "function") new ResizeObserver(() => { const w = document.getElementById("main").clientWidth; if (Math.abs(w - lastW) > 4) { lastW = w; drawCharts(); } }).observe(document.getElementById("main"));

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
    if (parentDismissed(t)) {
      errs.set(key, { message: "This task's theme was dismissed; it can't be answered." });
      scheduleRender();
      return;
    }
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

export const FEEDBACK_MINER_HTML = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="omnigent-template" content="feedback-miner">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Feedback miner</title>
<style>${PAGE_STYLE}</style>
</head>
<body>
${PAGE_BODY}
<script>${PAGE_SCRIPT}</script>
</body>
</html>
`;

export const FEEDBACK_MINER_GUIDE = [
  "# Feedback miner",
  "",
  "One product area per Feedback miner. Name the area and its feedback sources, check the sources work, plan the pass, then mine on a schedule: group feedback into themes and track each theme's count.",
  "",
  "## Single-owner mining",
  "",
  "Before Go, while stage is `new`, `evaluating`, `planned` or `not_feasible` and no owner is recorded, the receiving space session handles answers itself. `start_mining` conditionally sets `mining`, `owner_session_id` and `owner_space_id`. Once `owner_session_id` is set, only that session can control the miner or answer its tasks. Check `sys_session_get_info` and ownership; if missing or different, or the loop belongs to another session, refuse without starting a loop, doing its work or cancelling timers.",
  "",
  "This is agent-side guidance, not server-enforced: a page write after cleanup can remain. On refusal, remove a response only if its nonempty `response.answer_id` equals `params.answer_id`; use sys_space_records with `if_version`, re-reading on conflict and leaving other responses alone. Report `done` that only the person who started the miner can answer from their own space session.",
  "",
  "If `owner_space_id` is set and differs from this space's ID, this miner was copied. Adopt it before handling an action: never message the source's loop; clear `cadence_timer_id` and `stall_timer_id` without sys_timer_cancel. First repair copied tasks with `if_version`: clear their source `session_id`; return `running` tasks to `todo` with a note, and make a task waiting on a pull request `blocked` with options: drive it here or leave it to the original miner. For a new question, clear the old response and set a new `asked_at`. Then set `owner_session_id` to this session and `owner_space_id` to this space using `if_version`; if it was `mining`, set `paused` with agent `feedback` and `status_note` that Resume continues here. Re-read on conflict; if another session claimed it, stop; in the same space a non-owner must still refuse. Missing `owner_space_id` alone is not proof of a copy. Resume starts this space's loop and timers; Pause or Stop need no source loop. For an answer without a local loop, the owner starts a paused loop and relays the answer without resuming work.",
  "",
  "## Privacy",
  "",
  "Records, tasks, specs, targets and the page carry only theme summaries, counts, and paraphrased examples with source references. Never store or repeat a person's name, email, user ID, handle, or a verbatim private message; refer to sources in aggregate (a ticket from last week). Strip personal data from every item, including specs and targets. The rule covers feedback authors and the people in the sources, not this space's own viewers, whose display name the page records in `by`.",
  "",
  "## Flow",
  "",
  '1. No `miners` record yet: the page asks what to listen to; `scan_sessions` fills `suggestions`, the person picks one ("Mine this") or names their own area; the page creates the single `miners` record (stage `new`), requesting `evaluate_sources`.',
  "2. `evaluate_sources`: `evaluating`, then `planned` or `not_feasible`.",
  "3. `planned`: the person sends feedback (`revise_plan`) or says go (`start_mining`). A planning action arriving after Go refuses without changing anything: report `done` that the miner is already running; pause or stop it first, re-checking the stage after any write conflict.",
  "4. `mining`, `paused` and `done` change through `control_mining`; `mine_once` runs a pass between scheduled ones.",
  "",
  'Before go, the person can discard the area ("Pick a different area"); the page deletes the `miners` record with its sources, themes and tasks, resets the picked suggestion to `saved` (or `not_feasible`), and any action about the old area is moot: report it done plainly.',
  "",
  "## Checking the sources",
  "",
  "Work read-only. For each source the person named (or ones you propose), create a `sources` record with kind, location, tools and filters. Check it: readable through the MCP servers and tools connected here, and does a small sample read return usable items? Set `check`: `readable` or `unavailable` with a note and `checked_at`. Name every unreadable source in the plan and `feasibility`; mark it `skipped`. If none is readable, fill `unblockers` (which tool to connect, exact names) and set stage `not_feasible`; do not invent items or read them through unrelated means.",
  "",

  "",
  "## Collections",
  "",
  "- `miners`: at most one record (rule `one_miner`); this is the miner. `sources_hint` (draft sources from a suggestion), `feasibility` (the per-source checks), `plan` (summary, markdown, `cadence_s` seconds, default 604800 weekly, 120-1000000 (the timer limit); `max_themes`, default 24; `filters`; revision), `feedback` (the conversation: feedback, go and context from the person, agent from you; keep at most 50, dropping the oldest or shortening the newest to fit 26,624 UTF-8 bytes; the 30,720-byte guard keeps room for metadata), `evidence` (motivating sessions), `status_note` (a one-line live status by the controls), `owner_session_id` and `owner_space_id`, and the `cadence_timer_id` and `stall_timer_id` timers (see stalls).",
  "- `suggestions`: candidate areas from `scan_sessions` (title, description, draft sources, evidence). Set `status` explicitly: `open`, `picked`, `dismissed`, `not_feasible` (picked then discarded), or `saved` (not open). At most 30 open and 100 total, each within 26,624 bytes; before scanning, delete the oldest dismissed as needed, retaining the rest for deduplication.",
  "- `sources`: one per feedback source. `kind` is `support_tickets`, `issue_tracker`, `chat_channel`, `usage_data`, `survey` or `other`; `location` and `tools` say where and what reads it. `checkpoint` is its own resume point (a timestamp or cursor); advance it only after a pass classifies the items it covers, so a failed pass re-reads them. `items_seen` and `last_pass` summarize the last pass; `status` is `active` or `skipped`.",
  "- `themes`: one record per theme. Status `tracking` (counted by the cap), `proposed` (found in a pass or added on the page), `promoted_spec`, `promoted_target`, or `dismissed`. `counts` holds one entry per period `{at, period, value}` (a short `period` label, e.g. a week), at most 52; `total` is the all-time sum and `trend` is `new`, `rising`, `steady` or `falling`. `examples` holds at most 10 short paraphrased references `{source, ref, note}`. Keep each record within 26,624 bytes. The page refuses to dismiss a theme with linked unanswered tasks; `respond_to_task` refuses answers for a dismissed theme's tasks; the loop retires its open work as `skipped`.",
  "- `tasks`: concrete work items. Kind `check_source`, `mine`, `analyze`, `draft_spec`, `write_target`, `review` or `other`. Status todo, running, needs_approval, needs_input, blocked, done, failed or skipped. Keep each task at most 20,480 UTF-8 bytes before its response and 26,624 after; shorten old details first. Link one to its theme with `theme_id` where it applies, and set `session_id` to the working session.",
  "",
  "In `sources`, `themes` and `tasks`, `miner_id` is always the ID of the one `miners` record.",
  "",
  ...waitingOnPersonGuide({
    additionalWaitingClause: '; a `planned` miner shows "Plan waiting for your go"',
    afterQuestionCheck: "After Go, the loop and worker repeat this check before acting. ",
    legacyAnswerQualifier: "after Go when",
    preStartAnswer:
      "For a pre-start answer, require the matching `answer_id`, apply it directly to the source check or the plan (bump the plan revision if changed), and move the task on without a loop. Re-read the miner before acting; if Go set an owner, follow the owner and loop rules. ",
  }),
  "## Running a pass",
  "",
  "1. One pass at a time: if a pass task is still running, do not start another.",
  "2. For each `active` source, read items newer than its `checkpoint`, bounded to a sample per pass (the plan's filters apply). Skip `skipped` sources; say so in the result.",
  "3. Classify each item into an existing theme, or create a new one (status `proposed`) when at least two items agree and no theme covers them; merge near-duplicates into the older theme. Stay within the plan's theme cap: promote or dismiss before adding past it, and never drop a counted mention to make room.",
  "4. Apply counts idempotently. Each pass carries a fresh `pass_id`. Before writing counts, record the pass's per-theme deltas on the miner as `pending_pass`: `pass_id` plus one `{theme_id, delta}` per touched theme. Then one conditional write per touched theme adds its recorded delta to the theme's period entry and `total`, and stamps `last_pass_id` with the `pass_id`; a theme already stamped with that `pass_id` is a no-op, so a retried apply never double-counts. `counts` holds one entry per period `{at, period, value}`: the first pass in a period creates it, a later pass in the same period adds its delta to the stored entry, never a second entry. A period with zero mentions still gets a 0 entry, so the trend falls. Recompute `trend`; `total` is the independent all-time sum, unchanged when `counts` is compacted. Past 52 entries, merge the oldest adjacent periods into one entry holding their summed value: compacted history is aggregated counts, not averages. Refresh at most 3 paraphrased `examples` with references, stripped of personal data.",
  "5. Recovery and checkpoints. If a pass dies after recording `pending_pass`, recovery re-applies the recorded deltas — never deltas recomputed from re-read items — so earlier passes stand and the interrupted pass applies exactly once. If it dies before recording, nothing changed; restart from the unchanged checkpoints. Advance each source's `checkpoint` (and set `items_seen`, `last_pass`, mark the pass task `done`) only after every touched theme is stamped; a lagging source re-reads its items harmlessly, because recorded deltas apply once. Clear `pending_pass` then.",
  "6. Keep `status_note` current (the last pass's date and the counts). A pass reads and writes records only; it never changes code, opens tickets, or messages anyone.",
  "",
  "## Promoting a theme",
  "",
  "Theme cards send `promote_theme` with `theme_id` and `mode`. After Go the loop is the only agent-side writer of `themes`: the space session verifies ownership and sends the theme ID, mode and note to the loop with sys_session_send. Before Go there is no loop; the receiving session acts itself.",
  "",
  "- **Spec** (`mode` `spec`): draft the theme's `spec` as short markdown: problem, proposal, evidence (counts and sources). Open a pull request containing it, create a `draft_spec` task with its link, and drive the PR through review and CI to merge-ready; not done when opened. Set the theme's status `promoted_spec`.",
  "- **Hill climber target** (`mode` `target`): write the theme's `target` as a ready-to-use description the person can paste into a Hill climber space: the metric to improve, its direction, how to measure it, a reasonable target, and the evidence for climbing it. Do not write into another space or start a climb there; deliver text the person pastes and set the theme's status `promoted_target`.",
  "",
  "Merging the spec PR, deploying, or anything touching shared, staging or production systems waits for approval through a `needs_approval` task; both follow the privacy rule. Promoted themes free a tracking slot but stay for reference; when full, trim the oldest dismissed, then the oldest promoted.",
  "",
  ...workingInParallelGuide({
    coordinator: "loop",
    sharedRecords: "`themes` and `sources`",
    workerIntro:
      "While a pass runs, read independent sources at the same time, each in its own subagent or child session, on its own task whose `session_id` is that session.",
    coordinationNote: ", so no mention is lost or counted twice",
    additionalBullets: [
      "One writer classifies items and updates `themes`; workers return raw findings (source, paraphrase, count) to the loop, which applies them.",
      "Reads that are cheap together can share one worker; keep the pass bounded either way.",
    ],
    explainDirectChildren: false,
  }),
  ...checkingForStallsGuide({
    templateName: "Feedback miner",
    coordinator: "loop",
    workUnit: "miner",
    startCondition: "starts or resumes",
    stopCondition: "is paused, stopped or done",
    staleSigns:
      "a pass task running for more than an hour, a source whose `last_pass` is a full period old, or a promotion task whose pull request moved or stalled",
  }),
  "## Conventions",
  "",
  "- Write ISO 8601 UTC timestamps in `at` and `updated_at`.",
  "- Read a record before replacing it, and retry on a conflict.",
  "- `themes.counts` holds at most 52 periods and the whole serialized UTF-8 theme record must fit within 26,624 bytes, leaving room in the 30,720-byte rule guard.",
  '- The page\'s "See an example miner" view and the template preview show made-up data; they never write records.',
  "- Write for a reader: short, specific summaries; no personal data or internal IDs.",
].join("\n");

export const FEEDBACK_MINER_REVISION: CreateSpaceRevisionRequest = {
  html: FEEDBACK_MINER_HTML,
  sdk_version: 1,
  capabilities: ["data.read", "data.write"],
  collections: {
    [FEEDBACK_MINER_MINERS_COLLECTION]: FEEDBACK_MINER_MINER_SCHEMA,
    [FEEDBACK_MINER_SUGGESTIONS_COLLECTION]: FEEDBACK_MINER_SUGGESTION_SCHEMA,
    [FEEDBACK_MINER_SOURCES_COLLECTION]: FEEDBACK_MINER_SOURCE_SCHEMA,
    [FEEDBACK_MINER_THEMES_COLLECTION]: FEEDBACK_MINER_THEME_SCHEMA,
    [FEEDBACK_MINER_TASKS_COLLECTION]: FEEDBACK_MINER_TASK_SCHEMA,
  },
  guide: FEEDBACK_MINER_GUIDE,
  constraints: [
    {
      name: "one_miner",
      kind: "max_records",
      collection: FEEDBACK_MINER_MINERS_COLLECTION,
      max: 1,
      message:
        "This Feedback miner already has an area. Create another Feedback miner from the template for a new one.",
    },
    {
      name: "tracked_themes",
      kind: "max_records",
      collection: FEEDBACK_MINER_THEMES_COLLECTION,
      max: 24,
      where: { status: "tracking" },
      message: "There are already 24 tracked themes. Promote or dismiss some before tracking more.",
    },
    {
      name: "retained_themes",
      kind: "max_records",
      collection: FEEDBACK_MINER_THEMES_COLLECTION,
      max: 100,
      message: "Theme history is full. Remove old dismissed themes before adding more.",
    },
    {
      name: "open_suggestions",
      kind: "max_records",
      collection: FEEDBACK_MINER_SUGGESTIONS_COLLECTION,
      max: 30,
      where: { status: "open" },
      message: "There are already 30 open suggestions. Dismiss some before scanning again.",
    },
    {
      name: "retained_suggestions",
      kind: "max_records",
      collection: FEEDBACK_MINER_SUGGESTIONS_COLLECTION,
      max: 100,
      message:
        "Suggestion history is full. Remove old dismissed suggestions before scanning again.",
    },
    ...[
      [FEEDBACK_MINER_SOURCES_COLLECTION, "source_miner", "A source must belong to the miner."],
      [FEEDBACK_MINER_THEMES_COLLECTION, "theme_miner", "A theme must belong to the miner."],
      [FEEDBACK_MINER_TASKS_COLLECTION, "task_miner", "A task must belong to the miner."],
    ].map(([collection, name, message]) => ({
      name: name as string,
      kind: "reference" as const,
      collection: collection as string,
      field: "miner_id",
      target: FEEDBACK_MINER_MINERS_COLLECTION,
      on_delete: "cascade" as const,
      message: message as string,
    })),
    {
      name: "task_theme",
      kind: "reference",
      collection: FEEDBACK_MINER_TASKS_COLLECTION,
      field: "theme_id",
      target: FEEDBACK_MINER_THEMES_COLLECTION,
      on_delete: "unset",
    },
  ],
  actions: [
    {
      name: "scan_sessions",
      description:
        "Suggest product areas worth mining for this Feedback miner from the person's recent sessions: list them with " +
        "sys_session_list (about the last 2 weeks, at most 30, preferring the project of this space's " +
        "session; skip this space's own sessions) and read only a little of each: its title, its journal " +
        "when that is available, else its last few messages with sys_session_get_history. Look for a " +
        "product area whose feedback keeps coming up, with sources that could back it: a support ticket " +
        "queue, an issue tracker, a chat channel, usage data, or a survey. If params.hint is set, focus " +
        "on it. Create up to 5 `suggestions` records with status `open`: a short title naming the area, " +
        "a description of the feedback pattern (light Markdown is fine), a draft `sources_hint` (kinds " +
        "and where each would live, as the person would name them), and `evidence` (session_id, session " +
        "title, a one-line note). Skip anything matching an existing suggestion (any status) or the " +
        "`miners` record. Before creating suggestions, delete the oldest dismissed records as needed " +
        "to keep at most 100 total; retain the rest for deduplication. Create no more than the available " +
        "slots under the 30-open and 100-total limits. Otherwise read only: do not change code or start " +
        "anything, or touch `miners`. Summary: one line per suggestion, or why nothing promising turned " +
        "up. Read sessions in parallel where you can.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: { hint: text(500) },
      },
    },
    {
      name: "evaluate_sources",
      description:
        "Decide whether this Feedback miner's area (its one `miners` record) can be mined, then draft a " +
        'plan or explain why not, as the guide\'s "Checking the sources" section says. If params.miner_id ' +
        "is present and does not match the current miner, leave it unchanged, append agent feedback that " +
        "the area changed since this context was written, and report `done` asking the person to review " +
        "the area and resend it. Read the miner first: if its stage is already `mining`, `paused` " +
        "or `done`, refuse without changing anything and report `done`: 'It is already running; pause " +
        "or stop it first.' Re-check the stage after any conditional-write conflict before retrying. " +
        "If none exists, report `failed`: 'No area picked yet.' If miner_id is absent, behave as before. " +
        "Set stage `evaluating` " +
        "first using sys_space_records with `if_version` (SDK `ifVersion`); use conditional writes for " +
        "the results, re-reading and re-checking miner_id after conflicts. " +
        "Investigate read-only: for each source named in params.context, the description or " +
        "`sources_hint`, create a `sources` record; check it is readable through the tools connected " +
        "here, with a small sample read that returns usable items; set its `check` verdict, and mark " +
        "unreachable ones `skipped`. Do not change code, message anyone, or " +
        "read sources through unrelated means. Then either set stage `not_feasible` with " +
        "`reasons` and `unblockers` (no readable source), or write `plan` (summary; markdown with the " +
        "sources, filters, per-pass bounds and privacy rule; `cadence_s` seconds, default 604800 " +
        "weekly, between 120 and 1000000 (the timer limit); `max_themes`, default 24; `filters`; " +
        "revision 1 or previous + 1) and set " +
        "stage `planned`. params.context is extra information from the person: take it into account, " +
        "adding an agent `feedback` entry saying what it changed. Follow the guide's privacy rule " +
        "everywhere. Summary: the verdict plus the plan's summary or main blocker. Check independent " +
        "sources in parallel. Ignore params.request_id; it identifies the request.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: { context: text(4000), request_id: id(100), miner_id: id(100) },
      },
    },
    {
      name: "revise_plan",
      description:
        "The person gave params.feedback on the plan (the page also appends it to the miner's `feedback`). " +
        "Read the miner first: if its stage is already `mining`, `paused` or `done`, refuse without " +
        "changing anything and report `done`: 'It is already running; pause or stop it first.' Re-check " +
        "the stage after any conditional-write conflict, before retrying. " +
        "If params.miner_id or params.plan_revision is given and does not match the current miner or plan, " +
        "leave the plan unchanged, append agent `feedback` that the plan changed since this feedback was " +
        "written, and report `done` asking the person to review the current plan and send the feedback again. " +
        "Check each supplied binding; if both are missing, behave as before. Apply the revision via " +
        "sys_space_records using `if_version` (SDK `ifVersion`); on conflict re-read and re-check the binding " +
        "before retrying. " +
        "Revise `plan` (increment its revision), `sources` and `feasibility` as needed: new or renamed " +
        "sources, filters, cadence or theme cap. Keep stage `planned`, or set `not_feasible` with reasons " +
        "if the feedback shows the sources cannot work. Append a `feedback` entry of kind `agent` that says " +
        "briefly what changed. Do not start mining. Summary: what changed. Ignore params.request_id.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["feedback"],
        properties: {
          feedback: text(4000),
          request_id: id(100),
          miner_id: id(100),
          plan_revision: { type: "number", minimum: 1 },
        },
      },
    },
    {
      name: "start_mining",
      description:
        "The person said go; params.note is optional. Read the miner and plan: if both params.miner_id and " +
        "params.plan_revision are present and either does not match, do not start; leave the stage planned, " +
        "append agent feedback that the plan changed, and report `done`: 'The plan changed before it was " +
        "approved; review it and press Go again.' If either parameter is missing, behave as before. " +
        "If `owner_space_id` is set and differs from this space, adopt the copy as the guide says. " +
        "Get this session ID with sys_session_get_info; refuse if `owner_session_id` names another. " +
        "Check stage `planned` and the same revision, then set `mining`, `owner_session_id` to this ID " +
        "and `owner_space_id` to this space via sys_space_records using `if_version` (SDK `ifVersion`); on conflict re-read and " +
        "recheck rather than starting a changed plan. " +
        "Start a child session (sys_session_create) with the space ID, plan and guide. Record it as this " +
        "action's session and report `done` once the loop and first tasks exist. Then, in this " +
        "session and not the loop session, set the cadence timer with sys_timer_set using the plan's " +
        "`cadence_s` seconds and `repeat` true (the server refuses intervals under 120 seconds or above " +
        "1000000, and keeps timers only for top-level sessions: report any refusal in `status_note`) " +
        "and save its ID in " +
        "`cadence_timer_id`, plus the hourly stall check as the " +
        'guide\'s "Checking for stalls" section says. The guide\'s "Running a pass" section describes the loop. ' +
        "The person approved the plan, not every step: merging or closing the spec pull request, " +
        "deploying, contacting people, and anything that touches shared, staging or production systems " +
        "needs a `needs_approval` task and respond_to_task. Opening a spec pull request is allowed once a " +
        'theme is promoted, as the guide\'s "Promoting a theme" section says. Run independent source ' +
        'reads in parallel as the guide\'s "Working in parallel" section says. Summary: what the loop ' +
        "does first. Ignore params.request_id.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: {
          note: text(4000),
          request_id: id(100),
          miner_id: id(100),
          plan_revision: { type: "number", minimum: 1 },
        },
      },
    },
    {
      name: "respond_to_task",
      description:
        "If the task's theme is `dismissed`, do nothing and report `done` naming the dismissal. " +
        "If `owner_space_id` is set and differs from this space, adopt as the guide says. Before Go, if stage is " +
        "`new`, `evaluating`, `planned` or `not_feasible` and no `owner_session_id`, the receiving space " +
        "session handles this answer itself; no owner or loop is required. Otherwise compare this session ID " +
        "to owner_session_id and follow the guide's owner and child-loop checks. If refused, do not act or " +
        "cancel timers; if nonempty response.answer_id equals params.answer_id, remove only " +
        "that response using `if_version`; re-read on conflict and leave other responses alone. Report `done` that " +
        "only the person who started the miner can answer. Otherwise reject if params has asked_at but the task does not, " +
        "or the task has asked_at but params does not; also reject if both asked_at values differ or a supplied " +
        "question digest differs. When both timestamps are absent, require params.question to match the question " +
        "digest in the guide. Leave the task waiting, add nothing to it and report `done`. For a pre-start " +
        "answer, if `params.answer_id` is missing, do not act. If the task waits without a response, write decision, text and " +
        "answer_id via sys_space_records with `if_version`; re-read on conflict. Act only if nonempty response.answer_id equals params.answer_id, or after Go a legacy response " +
        "has no answer_id and its decision and text match. Otherwise report `done`: 'That question was already answered.' " +
        "Re-read the miner; if Go set an owner, apply the owner checks and loop path. For pre-start " +
        "apply the answer to the source check or plan, bump its revision if changed, and move the task on; do not " +
        "start mining. After Go send the task ID and answer to the loop session with sys_session_send, including " +
        "asked_at, question and answer_id; the loop relays it to the worker. Do not send directly to the " +
        "task's session. If sending says it is not this session's child, apply the same ID-only cleanup and report.",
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
      name: "control_mining",
      description:
        "Change the miner's state. If `owner_space_id` is set and differs from this space, adopt as the guide says " +
        "before handling the command. For an adopted copy, Pause or Stop needs no loop; Resume starts a new " +
        "loop and timers here. Otherwise compare this session ID (sys_session_get_info) to the miner's " +
        "owner_session_id; if a loop exists, verify it is this session's child. If ownership is missing or " +
        "different, or the loop is another session's, you must not start a new loop, carry out the work or " +
        "cancel its timers; report `done` that only " +
        "the person who started the miner can control it from their own space session. " +
        "Only the owner may replace its own ended loop; a send refusal is not proof it ended. If sending " +
        "says the loop is not this session's child, do not change state or cancel timers; report the same " +
        "owner-only message. `pause`: " +
        "tell the local loop, if any, to stop after its current step, then set " +
        "stage `paused`. `resume`: set stage `mining` and continue the loop (start a new loop session if " +
        "the old one ended); for a `done` miner this means mining further with the same sources. `stop`: stop the " +
        "local loop if any, mark open tasks `skipped`, set stage `done`, and write `status_note` with the final " +
        "summary (themes tracked and rising, totals, any pull request still in flight). Pause and stop cancel " +
        "the cadence timer and the stall check's timer (sys_timer_cancel) and clear `cadence_timer_id` and " +
        '`stall_timer_id`; resume sets them again, as the guide\'s "Checking for stalls" section says. ' +
        "Summary: the new state.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["command"],
        properties: { command: oneOf("pause", "resume", "stop") },
      },
    },
    {
      name: "mine_once",
      description:
        'Run one pass now, under the approved plan, as the guide\'s "Running a pass" section says. If ' +
        "`owner_space_id` is set and differs from this space, adopt the copy as the guide says, without touching " +
        "source timers or the source loop. Otherwise verify this session owns the miner and any loop is its " +
        "child; refuse a non-owner. Do not run while paused or while another pass is running; report instead. " +
        "Send a pass request to the loop with sys_session_send; it reads each active source newer than its " +
        "checkpoint, classifies items, updates themes and advances checkpoints as the guide says. Ask approval " +
        "before anything that touches shared, staging or production systems or contacts people. " +
        "Summary: the pass result in one line.",
      params: { type: "object", additionalProperties: false, properties: {} },
    },
    {
      name: "promote_theme",
      description:
        'Draft a destination for one theme, as the guide\'s "Promoting a theme" section says. If ' +
        "`owner_space_id` is set and differs from this space, adopt the copy as the guide says, without " +
        "touching the source loop or timers. Otherwise verify this session owns the miner " +
        "(sys_session_get_info against `owner_session_id`) and any loop is its child; refuse a non-owner " +
        "and report `done` that only the person who started the miner can promote from their own space " +
        "session. Read the theme (params.theme_id); if it does not exist, report `failed` naming it. " +
        "Before Go there is no loop: the receiving space session handles the promotion itself. After Go, " +
        "send the theme ID, mode and note to the loop session with sys_session_send; the loop is the only " +
        "writer of `themes` and does the work: for `mode` `spec`, it writes the theme's `spec` (problem, " +
        "proposal, evidence from its counts and sources), opens a pull request containing it, creates a " +
        "`draft_spec` task carrying the link and current state, and sets the theme's status `promoted_spec`; " +
        "it drives the pull request through review and CI until it is merge-ready, asking before merging. " +
        "For `mode` `target`, it writes the theme's `target`: a ready-to-use Hill climber target " +
        "description (the metric to improve, its direction, how to measure it, a reasonable target, the " +
        "evidence) the person pastes into a Hill climber space themselves; the loop must not write into " +
        "another space or start a climb there. It sets the theme's status `promoted_target`. Either way, " +
        "keep every word inside the guide's privacy rule: no names, emails or user IDs, and no verbatim " +
        "private messages. Do not re-promote a theme that already has the requested destination; refresh " +
        "its text only if params.note asks for a revision. params.note is optional context from the person. " +
        "Summary: what was drafted and where it lives.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["theme_id", "mode"],
        properties: {
          theme_id: id(100),
          mode: oneOf("spec", "target"),
          note: text(1000),
        },
      },
    },
  ],
};
