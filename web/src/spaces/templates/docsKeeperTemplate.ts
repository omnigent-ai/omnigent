// Docs keeper template: one space per repository's docs set, from picking the target to keeping
// it current. Its page is fixed and draws everything from records; the space session does the
// work through the actions. The style and script are plain modern JavaScript and CSS inside
// template literals: keep them free of backticks, `${`, and unescaped backslashes.

import type { CreateSpaceRevisionRequest } from "../api/spaceApi";
import {
  checkingForStallsGuide,
  SPACE_INTERACTION_HELPERS,
  SPACE_KIT_HELPERS,
  SPACE_QUESTION_HELPERS,
  SPACE_TASK_HELPERS,
  waitingOnPersonGuide,
  workingInParallelGuide,
} from "./templateKit";

export const DOCS_KEEPER_KEEPERS_COLLECTION = "keepers";
export const DOCS_KEEPER_SUGGESTIONS_COLLECTION = "suggestions";
export const DOCS_KEEPER_ITEMS_COLLECTION = "items";
export const DOCS_KEEPER_DRIFTS_COLLECTION = "drifts";
export const DOCS_KEEPER_TASKS_COLLECTION = "tasks";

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
const bool = { type: "boolean" };
const keeperId = text(100);

const evidence = (max: number) =>
  list(
    {
      type: "object",
      required: ["title"],
      properties: { session_id: text(100), title: text(300), note: text(1000) },
    },
    max,
  );

// The target and everything decided about it: the docs set, the workability check, the plan
// (cadence, doc PR mode and caps), the checkpoint and the conversation.
export const DOCS_KEEPER_KEEPER_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["title", "stage"],
  properties: {
    title: id(200),
    description: text(4000),
    source: oneOf("suggested", "user"),
    stage: oneOf("new", "evaluating", "planned", "not_feasible", "active", "paused", "done"),
    evidence: evidence(20),
    target: {
      type: "object",
      properties: {
        repo: text(300),
        docs_paths: list(text(300), 20),
        notes: text(2000),
      },
    },
    workable: {
      type: "object",
      properties: {
        verdict: oneOf("feasible", "caveats", "not_feasible"),
        prs_listable: oneOf("yes", "partial", "no"),
        prs_note: text(1000),
        paths_exist: oneOf("yes", "partial", "no"),
        paths_note: text(1000),
        build: oneOf("pass", "warn", "fail", "none"),
        build_note: text(1000),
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
        cadence_interval_s: { type: "number", minimum: 120, maximum: 1000000 },
        doc_pr_mode: oneOf("per_pr", "batched"),
        open_pr_cap: { type: "number", minimum: 1, maximum: 8 },
        drift_cadence_days: { type: "number", minimum: 1 },
        stale_definition: text(2000),
        revision: { type: "number", minimum: 1 },
      },
    },
    checkpoint: {
      type: "object",
      properties: {
        last_pr: text(200),
        since: time,
        note: text(500),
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
    schedule_timer_id: id(100),
    stall_timer_id: id(100),
    updated_at: time,
  },
};

// A candidate docs set from scanning the person's sessions.
export const DOCS_KEEPER_SUGGESTION_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["title", "status"],
  properties: {
    title: id(200),
    description: text(2000),
    evidence: evidence(10),
    target: {
      type: "object",
      properties: { repo: text(300), docs_paths: list(text(300), 10) },
    },
    status: oneOf("open", "picked", "dismissed", "saved"),
    updated_at: time,
  },
};

// One merged source pull request, and what keeping the docs current did about it.
export const DOCS_KEEPER_ITEM_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["keeper_id", "title", "source_pr", "status", "open", "pr_open"],
  properties: {
    keeper_id: keeperId,
    title: id(300),
    source_pr: text(200),
    merged_at: time,
    change_summary: text(2000),
    affected_pages: list(text(300), 20),
    status: oneOf(
      "checking",
      "no_change",
      "drafting",
      "doc_pr_open",
      "in_review",
      "merge_ready",
      "merged",
      "dismissed",
    ),
    open: bool,
    pr_open: bool,
    doc_pr: text(300),
    note: text(2000),
    updated_at: time,
  },
};

// One page the drift sweep flagged as no longer matching the code.
export const DOCS_KEEPER_DRIFT_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["keeper_id", "page", "finding", "status", "open", "pr_open"],
  properties: {
    keeper_id: keeperId,
    page: text(300),
    finding: text(4000),
    status: oneOf("flagged", "fixing", "resolved", "dismissed"),
    open: bool,
    pr_open: bool,
    doc_pr: text(300),
    note: text(500),
    updated_at: time,
  },
};

// A work item; approval, input and blocked tasks can wait on the person.
export const DOCS_KEEPER_TASK_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["keeper_id", "title", "status"],
  properties: {
    keeper_id: keeperId,
    item_id: text(100),
    drift_id: text(100),
    title: id(300),
    detail: text(4000),
    kind: oneOf("docs_update", "drift_fix", "sweep", "review", "merge", "other"),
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

// Page polling budget: the space bridge allows 240 requests per rolling minute. The keeper
// record keeps the fast poll; other collections poll slower and their continuation walks are
// spaced out and staggered, so the worst case stays under budgetPerMinute (see the test).
export const DOCS_KEEPER_POLLING = {
  fastPollMs: 3000,
  steadyPollMs: 6000,
  rarePollMs: 15000,
  walkEveryMs: 60000,
  walkDelayStepMs: 7000,
  maxExtraPages: 9,
  progressPollMs: 4000,
  trackPollMs: 2500,
  trackIdsPerWatch: 20,
  budgetPerMinute: 180,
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
.item { padding: 10px 0; border-top: 1px solid var(--border); }
.item:first-child { border-top: none; padding-top: 2px; }
.pages { font: 12px ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--text-2); }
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
  <h1 class="row" style="gap:6px"><svg width="20" height="16" viewBox="0 0 20 16" aria-hidden="true"><path d="M3 1 h9 a3 3 0 0 1 3 3 v11 h-9 a3 3 0 0 0 -3 3 Z M3 1 v17 M15 5 h2 v11" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/></svg>Docs keeper</h1>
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
  const COLLS = ["keepers", "suggestions", "items", "drifts", "tasks"];
  // The host limits serialized action params to 8 KiB; leave 128 bytes of headroom.
  const ACTION_PARAMS_BUDGET = 8192 - 128;
  const ACTION_TEXT_FIELDS = { scan_sessions: ["hint", 500], evaluate_target: ["context", 4000], revise_plan: ["feedback", 4000], start_keeper: ["note", 4000], respond_to_task: ["text", 4000] };
  const ui = { demo: false, preview: false, confirm: null, open: {} };
  const pagination = (() => {
    ${SPACE_KIT_HELPERS}
    return { watchEveryPage, mergeKnown };
  })();

  ${SPACE_INTERACTION_HELPERS}
  ${SPACE_QUESTION_HELPERS}
  ${SPACE_TASK_HELPERS}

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
  function fmtInterval(s) {
    if (!isNum(s) || s <= 0 || s > 1000000) return "";
    if (s % 86400 === 0) { const d = s / 86400; return d === 1 ? "day" : d + " days"; }
    if (s % 3600 === 0) { const hh = s / 3600; return hh === 1 ? "hour" : hh + " hours"; }
    if (s % 60 === 0) { const m = s / 60; return m === 1 ? "minute" : m + " minutes"; }
    return s + " seconds";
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
  function inlineMd(text, cls) {
    const span = document.createElement("div");
    span.className = cls || "desc";
    span.innerHTML = mdInline(String(text || "").replace(/\\s+/g, " ")); // mdInline escapes first
    return span;
  }
  const byCreated = (a, b) => (a.createdAt || "").localeCompare(b.createdAt || "");

  // ---------- example queue (made-up, in memory only) ----------
  const TICK = String.fromCharCode(96); // a Markdown code mark
  const demoAt = (i) => new Date(Date.now() - (12 - i) * 4 * 3600 * 1000 - 20 * 60 * 1000).toISOString();
  const DEMO = {
    keepers: [{ id: "x", value: {
      title: "Docs and runbooks of the sample jobs service", source: "suggested", stage: "active",
      description: "Three recent changes touched **jobs-service** behavior that its docs and runbooks describe. The docs kept lagging each merge.",
      evidence: [{ title: "Remove the legacy export command", note: "Two pages still documented the removed flag" }, { title: "On-call: stale export runbook", note: "The steps no longer match the service" }],
      target: { repo: "jobs-service", docs_paths: ["docs/", "runbooks/README.md", "feature-map/jobs.md"], notes: "Docs build runs with the repo's lint task." },
      workable: { verdict: "feasible", prs_listable: "yes", prs_note: "Merged PRs are listable through the connected Git host, newest first.", paths_exist: "yes", build: "pass", build_note: "The docs lint task runs in about a minute.",
        checks: [{ label: "Merged PRs listable", status: "pass", note: "With merge timestamps, through the connected Git host." }, { label: "Docs build", status: "pass" }, { label: "Merging", status: "warn", note: "Merging a doc PR needs your approval." }] },
      plan: { revision: 2, summary: "Keep jobs-service docs and runbooks current after every merged PR; doc PR per source PR.",
        markdown: "### Approach\\n- Each pass reads PRs merged since the checkpoint.\\n- One item per merged PR: check its diff against the docs set, update what went stale.\\n- Open one doc PR per source PR and drive it through review and CI.\\n\\n### Needs your approval\\n- Merging doc PRs\\n- Removing a page",
        cadence_interval_s: 86400, doc_pr_mode: "per_pr", open_pr_cap: 5, drift_cadence_days: 7,
        stale_definition: "A page is stale when it names a file, flag, command, default or step the change removed or changed." },
      checkpoint: { last_pr: "#482", since: demoAt(9), note: "Every merged PR through #482 has an item." },
      feedback: [{ text: "Runbooks matter more than the docs pages.", kind: "feedback", at: demoAt(10) }, { text: "Runbook paths added to the docs set.", kind: "agent", at: demoAt(10) }, { text: "Go", kind: "go", at: demoAt(9) }],
      status_note: "Pass finished 2h ago: 2 doc PRs open, 1 waiting for your merge approval.", updated_at: demoAt(11) } }],
    items: [
      ["i1", "#482", "Remove the legacy export command", "in_review", "Exporting changed shape; two pages and a runbook still described the removed flag.", ["docs/export.md", "runbooks/export-failure.md"], "#61"],
      ["i2", "#479", "Rename the jobs list API field", "drafting", "The API reference and the pagination example use the old field name.", ["docs/api.md"], null],
      ["i3", "#476", "Raise the default page size to 100", "doc_pr_open", "Three pages state the old default of 20.", ["docs/api.md", "docs/pagination.md", "README.md"], "#59"],
      ["i4", "#471", "Fix the jobs CLI examples", "merged", "Typo fixes only; the docs already matched.", ["docs/cli.md"], "#57"],
      ["i5", "#468", "Internal test refactor", "no_change", "No user-visible change; nothing to update.", [], null],
    ].map(([id2, pr, title, status, summary, pages, pr2], i) => {
      const value = {
        keeper_id: "x", title, source_pr: pr, merged_at: demoAt(9 - i), change_summary: summary,
        affected_pages: pages, status, open: !["no_change", "merged", "dismissed"].includes(status),
        pr_open: !!pr2 && status !== "merged", updated_at: demoAt(11 - i),
      };
      if (pr2) value.doc_pr = pr2;
      return { id: id2, value };
    }),
    drifts: [
      ["d1", "docs/quickstart.md", "Names the removed " + TICK + "--watch" + TICK + " flag; the command now watches by default.", "flagged"],
      ["d2", "runbooks/oncall.md", "Points at a metrics dashboard that was retired last month.", "fixing"],
    ].map(([id2, page, finding, status], i) => ({ id: id2, value: {
      keeper_id: "x", page, finding, status, open: status === "flagged" || status === "fixing",
      pr_open: false, updated_at: demoAt(8 + i),
    } })),
    tasks: [
      ["t1", "Merge doc PR #61 (export docs for #482)", "merge", "needs_approval", "i1", { ask: "Merge doc PR **#61**? It updates the export docs for #482. Review is approved and checks are green." }],
      ["t2", "Decide what to do with the removed --watch flag in quickstart.md", "drift_fix", "needs_input", null, { drift_id: "d1", ask: "The quickstart still shows " + TICK + "--watch" + TICK + ", which the command no longer takes. How should the page handle it?", options: ["Document that watching is now the default", "Remove the flag from the example", "Dismiss: the page is being rewritten"] }],
      ["t5", "Sweep the ops wiki for the same drift", "sweep", "blocked", null, { ask: "The ops wiki lives in a separate repository outside this docs set. Include it here, or leave it out?", options: ["Include it in this keeper", "Leave it out"] }],
      ["t3", "Update the jobs list field name in the API reference", "docs_update", "running", "i2", { detail: "Second pass over the pagination example." }],
      ["t4", "Record PRs merged since the last checkpoint", "sweep", "done", null, { result: "5 merged PRs; 5 items recorded." }],
    ].map(([id2, title, kind, status, iid, extra], i) => ({ id: id2, value: Object.assign({ keeper_id: "x", title, kind, status, order: i + 1, updated_at: demoAt(12 - i) }, iid ? { item_id: iid } : {}, extra) })),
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

  function setLocal(name, doc) { markFresh(fresh, name, doc.id, doc); live[name].set(doc.id, doc); if (name === "keepers") invalidatePreStartRetries(live.keepers); scheduleRender(); }
  function setDeleted(name, id) { markFresh(fresh, name, id, null); live[name].delete(id); if (name === "keepers") { retireObservedTarget(id); invalidatePreStartRetries(live.keepers); } scheduleRender(); }

  function applySnapshot(name, items, complete) {
    const map = mergeSnapshot(pagination.mergeKnown, live[name], items, complete, fresh, name, Date.now());
    if (name === "keepers") { for (const id of map.keys()) retireObservedTarget(id); invalidatePreStartRetries(map); }
    if (name === "tasks") {
      for (const [id, sent] of sentAnswers) {
        const d = map.get(id);
        if (!d || d.value.response || !NEEDS.includes(d.value.status)) sentAnswers.delete(id);
        else if (taskQuestion(d.value) !== sent.question) questionChanged(id, sent.question);
      }
      for (const [key, pending] of unresolvedAnswers) {
        if (!pending || !pending.taskId) continue; // not an answer lock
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
      intervalMs: index === 0 ? ${DOCS_KEEPER_POLLING.fastPollMs} : name === "suggestions" ? ${DOCS_KEEPER_POLLING.rarePollMs} : ${DOCS_KEEPER_POLLING.steadyPollMs},
      limit: 100,
      walkEveryMs: ${DOCS_KEEPER_POLLING.walkEveryMs},
      walkDelayMs: index * ${DOCS_KEEPER_POLLING.walkDelayStepMs},
    });
  });

  const { act, openAction, lastTracked, reconcileUnresolved } = createActionTools({
    client, actions, tracked, recent, busy, unresolved, unresolvedByKey: unresolvedAnswers, unresolvedTargets, unresolvedRequests, errs, scheduleRender,
    isDisabled: () => ui.demo || ui.preview, hideProgress: () => ui.demo, isProtected: (key) => ["eval", "rev", "go"].includes(key), blockedKey: "reset", openStatuses: OPEN,
    isKeyProtected: (key, name) => name === "respond_to_task", retryBlockedReason: preStartRetryBlock,
    retryUnknownMessage: "Retry to check its outcome before discarding the target.",
    retryKeyUnknownMessage: "Retry to check its outcome before answering this task again.",
    recoveredMessage: "The earlier request finished. Review the current state before continuing.", bindingChangedMessage: "The target or plan changed. Review it before continuing.",
    currentTarget: theKeeper, bindingFor: preStartBinding, sameBinding: samePreStartBinding,
    sameTarget: (binding) => { const k = theKeeper(); return !!k && k.id === binding.targetId && (k.createdAt || null) === binding.createdAt; },
    invalidateRetries: () => invalidatePreStartRetries(live.keepers),
    taskQuestion, getTask: (id) => live.tasks.get(id), questionChanged, answerLock, randomId,
    textFields: ACTION_TEXT_FIELDS, paramsBudget: ACTION_PARAMS_BUDGET,
  });

  function preStartBinding(key, k) {
    return recordBinding(k, key === "eval" ? null : k && k.value.plan ? k.value.plan.revision ?? null : null);
  }
  function samePreStartBinding(key, binding, k) {
    return sameRecordBinding(binding, k, key === "eval" ? null : k && k.value.plan ? k.value.plan.revision ?? null : null);
  }
  function invalidatePreStartRetries(keepers) {
    const current = newestKeeper(keepers);
    for (const key of ["eval", "rev", "go"]) {
      const error = errs.get(key);
      if (!error || !error.binding || samePreStartBinding(key, error.binding, current)) continue;
      if (unresolved.has(key)) errs.set(key, { message: "An earlier request belonged to a different target or plan; check its status.", binding: error.binding });
      else errs.delete(key);
    }
  }
  function preStartRetryBlock(key, binding) {
    const k = theKeeper();
    const original = binding || (errs.get(key) && errs.get(key).binding);
    if (original && !samePreStartBinding(key, original, k)) return "This request belongs to a different target or plan.";
    if (k && unresolvedTargets.has(key) && unresolvedTargets.get(key) !== k.id) return "This request belongs to a different target.";
    const allowed = key === "eval" ? ["new", "not_feasible"] : ["planned"];
    const evaluationRecovery = key === "eval" && unresolved.has(key) && k && k.value.stage === "planned";
    if (!k || (!allowed.includes(k.value.stage) && !evaluationRecovery)) return "The keeper has moved past this step.";
    const names = { eval: "evaluate_target", rev: "revise_plan", go: "start_keeper" };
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
      if (name === "keepers") options.id = pending.id;
      return cols[name].create(pending.value, options);
    }, msg);
  }
  function targetCreatePending() { return Object.keys(pendingCreates).some((key) => key === "own" || key.startsWith("pick:")); }
  function suggestionRecoveryBusy() { return busy.has("reset") || [...busy].some((key) => key.startsWith("offer:")); }
  async function mutate(name, id, change) {
    for (let i = 0; i < 4; i++) {
      const cur = await cols[name].get(id);
      if (!cur) throw new Error("It was deleted meanwhile.");
      const value = await change(JSON.parse(JSON.stringify(cur.value)), cur);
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
    new: ["Target picked", "accent"], evaluating: ["Checking", "accent"],
    planned: ["Plan ready", "warn"], not_feasible: ["Not workable", "crit"], active: ["Keeping docs current", "good"],
    paused: ["Paused", "serious"], done: ["Done", ""],
  };
  const stageBadge = (stage) => badge((STAGE[stage] || [stage])[0], (STAGE[stage] || [])[1]);
  const TASK = {
    todo: ["To do", ""], running: ["Running", "accent"], needs_approval: ["Needs approval", "warn"],
    needs_input: ["Needs input", "warn"], blocked: ["Blocked", "serious"], done: ["Done", "good"],
    failed: ["Failed", "crit"], skipped: ["Skipped", ""],
  };
  const ITEM = {
    checking: ["Checking", "accent"], no_change: ["No change", ""], drafting: ["Updating docs", "accent"],
    doc_pr_open: ["Doc PR open", "warn"], in_review: ["In review", "warn"], merge_ready: ["Merge-ready", "warn"],
    merged: ["Merged", "good"], dismissed: ["Dismissed", ""],
  };
  const DRIFT = {
    flagged: ["Flagged", "crit"], fixing: ["Fixing", "accent"], resolved: ["Resolved", "good"], dismissed: ["Dismissed", ""],
  };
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
  function newestKeeper(keepers) {
    let pick = null;
    for (const k of keepers.values()) if (!pick || (k.createdAt || "") > (pick.createdAt || "")) pick = k;
    return pick;
  }
  function theKeeper() { return newestKeeper(store.keepers); }
  const mine = (coll, k) => [...store[coll].values()].filter((d) => k && d.value.keeper_id === k.id);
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
  // A question whose item or drift was dismissed or finished no longer needs an answer, and a
  // task whose kind names a record but whose link is gone (retention cleared it) is orphaned.
  function questionSuppressed(t) {
    const driftFix = t.value.kind === "drift_fix";
    if (driftFix || ["docs_update", "merge", "review"].includes(t.value.kind)) {
      const link = driftFix ? t.value.drift_id : t.value.item_id;
      // A missing link means the record was removed (retention unsets it): the task is orphaned.
      if (!link) return true;
      const parent = driftFix ? store.drifts.get(link) : store.items.get(link);
      return !!parent && !parent.value.open;
    }
    return false;
  }
  const waiting = (t) => NEEDS.includes(t.value.status) && !t.value.response && !answerOf(t) && !questionSuppressed(t);
  const waitingTasks = (k) => mine("tasks", k).filter(waiting).sort((a, b) => NEEDS.indexOf(a.value.status) - NEEDS.indexOf(b.value.status));
  const { needsPanel, tasksCard } = createTaskCards({ h, ui, busy, drafts, field, respondTask,
    refAttrs: (task, title) => refAttrs("tasks", task, title), badge, TASK, NEEDS, md, errLine,
    getTasks: (k) => mine("tasks", k),
    getRelated: (t) => {
      const item = t.value.item_id && store.items.get(t.value.item_id);
      if (item) return item;
      const drift = t.value.drift_id && store.drifts.get(t.value.drift_id);
      return drift ? { value: { title: drift.value.page } } : null;
    },
    sentAnswers, waiting, rel, openSessionBtn, detailsBox, questionOf: (task) => taskQuestion(task.value), lockFor: answerLock, answerOf,
    isAnswerLocked: (key, question) => { const pending = unresolvedAnswers.get(key); return !!(pending && pending.question === question); },
  });
  function workingAction() {
    const e = openAction("evaluate_target"); if (e) return [e, "Checking whether merged changes and the docs set can be watched, then drafting a plan…"];
    const r = openAction("revise_plan"); if (r) return [r, "Revising the plan with your feedback…"];
    const s = openAction("start_keeper"); if (s) return [s, "Setting up the keeper…"];
    return null;
  }
  const planWaiting = (k) => !!k && k.value.stage === "planned" && !workingAction() && !busy.has("go") && !busy.has("rev") && unresolved.size === 0;
  function queueStats(k) {
    const items = mine("items", k);
    const drifts = mine("drifts", k);
    const open = items.filter((x) => x.value.open);
    const prs = items.filter((x) => x.value.pr_open).concat(drifts.filter((x) => x.value.pr_open));
    const mergeReady = items.filter((x) => x.value.status === "merge_ready");
    const openDrifts = drifts.filter((x) => x.value.open);
    const cp = (k.value.checkpoint || {});
    const plan = k.value.plan || {};
    return { items, drifts, open, prs, mergeReady, openDrifts, cp, cap: isNum(plan.open_pr_cap) ? plan.open_pr_cap : null };
  }

  // ---------- chrome ----------
  function renderConn() {
    const states = COLLS.map((n) => conn[n]);
    const status = document.getElementById("conn");
    if (!status) return;
    status.textContent = states.includes("reconnecting") ? "Reconnecting…" : states.includes("stale") ? "Offline, showing last data" : states.includes("loading") ? "Loading…" : "";
  }
  function renderTop() {
    const k = theKeeper();
    document.getElementById("crumb").textContent = k ? k.value.title : "";
    const n = k ? waitingTasks(k).length : 0;
    const plan = planWaiting(k);
    const node = document.getElementById("needs-top");
    if (!n && !plan) { node.replaceChildren(); return; }
    const text = plan && !n ? "⚑ Plan waiting for your go" : "⚑ " + (n + (plan ? 1 : 0)) + " waiting on you";
    node.replaceChildren(h("button", { type: "button", class: "needs-pill", title: "Show what's waiting for your approval or input",
      onclick: () => { const t = document.querySelector(".attn-target"); if (t && t.scrollIntoView) t.scrollIntoView({ behavior: "smooth", block: "start" }); } }, text));
  }
  const scrollPage = (top) => { if (typeof window.scrollTo === "function") window.scrollTo(0, top); };
  function setDemo(on) { ui.demo = on; store = on ? demo : live; ui.confirm = null; scheduleRender(); scrollPage(0); }
  const demoBanner = () => h("div", { class: "notice demo", role: "note" }, h("span", {}, h("strong", {}, "Example queue. "), "Made-up data showing what a running docs keeper looks like. Buttons are off here."),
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
      const k = theKeeper();
      content = [ui.demo ? demoBanner() : null, k ? renderKeeper(k) : renderPick()];
    }
    main.replaceChildren();
    append(main, content);
    renderTop(); renderConn();
    scrollPage(scrollY);
    if (focus) {
      const f = document.getElementById(focus.id);
      if (f) { f.focus(); try { if (focus.s !== null && focus.s !== undefined) f.setSelectionRange(focus.s, focus.e); } catch (_) {} }
    }
  }
  function stepper(stage) {
    const map = { new: 1, evaluating: 1, not_feasible: 1, planned: 2, active: 3, paused: 3, done: 3 };
    const idx = stage ? (map[stage] === undefined ? 1 : map[stage]) : 0;
    const names = ["Target", "Check", "Plan", "Keeping"];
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
        h("h2", {}, "Which docs should stay current?"),
        h("p", { class: "sub" }, "This Docs keeper follows one repository's docs set. Pick it here; the agent checks that merged changes and the docs can be watched, plans the work with you and runs it once you say go. For another repository later, create another Docs keeper from the template.")),
      stepper(null),
      h("section", { class: "grid2" }, scanCard(), ownCard()),
      errLine("reset"), suggestionsSection(),
      h("p", { class: "muted small-text", style: "margin-top:20px" }, "Not sure what a running keeper looks like? ",
        h("button", { type: "button", class: "link small-text", onclick: () => setDemo(true) }, "See an example queue")),
    ];
  }
  function scanCard() {
    const open = openAction("scan_sessions");
    const last = lastTracked("scan_sessions");
    const hint = () => (drafts["scan-hint"] || "").trim();
    const go = () => act("scan", "scan_sessions", hint() ? { hint: hint() } : {});
    return h("div", { class: "card stack" },
      h("h3", {}, "Suggest from my recent sessions"),
      h("p", { class: "sub small-text" }, "The agent reads your recent sessions and proposes docs sets that recent changes have been making stale: a repository's docs directory, feature maps, runbooks or READMEs."),
      h("p", { class: "muted small-text" }, "People with access to this space can see the suggestions and the session details they cite."),
      field("scan-hint", { placeholder: "Optional focus, e.g. “the on-call runbooks of the search service”", maxlength: 500, "data-omnigent-requires": "action", onEnter: go }),
      h("div", { class: "row" }, h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: !!open || busy.has("scan"), onclick: go },
        open ? "Scanning…" : busy.has("scan") ? "Requesting…" : store.suggestions.size ? "Scan again" : "Scan recent sessions")),
      errLine("scan"),
      actionStatus(open || last, { open: "Reading your recent sessions…" }));
  }
  function ownCard() {
    return h("div", { class: "card stack" },
      h("h3", {}, "…or name the docs set yourself"),
      h("p", { class: "sub small-text" }, "Say what should stay current. The agent checks whether merged changes and the docs can be watched, then drafts a plan."),
      field("own-title", { placeholder: "e.g. Docs and runbooks of the search service", maxlength: 200, "data-omnigent-requires": "write", onEnter: () => pick(null) }),
      field("own-desc", { multiline: true, rows: 3, maxlength: 4000, placeholder: "Context (optional): the repository, which doc paths matter, how changes are merged, any docs build or lint command", "data-omnigent-requires": "write" }),
      h("div", { class: "row" }, h("button", { type: "button", class: "primary", "data-omnigent-requires": "write", disabled: busy.has("own") || [...busy].some((k) => k.startsWith("pick:")) || targetCreatePending() || suggestionRecoveryBusy(), onclick: () => pick(null) }, busy.has("own") ? "Starting…" : "Keep these docs current")),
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
        if (s.target && s.target.repo) value.target = Object.assign({}, s.target);
      } else if (!value) {
        const title = (drafts["own-title"] || "").trim();
        if (!title) throw new Error("Name the docs set first.");
        value = { title, stage: "new", source: "user", updated_at: nowIso() };
        const desc = (drafts["own-desc"] || "").trim();
        if (desc) value.description = desc;
      }
      if (!pendingCreates[key]) pendingCreates[key] = { value: JSON.parse(JSON.stringify(value)), id: randomId("pick") };
      value = pendingCreates[key].value;
      const doc = await createPending("keepers", key);
      if (!doc) return;
      setLocal("keepers", doc);
      if (!sugg) {
        if ((drafts["own-title"] || "").trim() === value.title) drafts["own-title"] = "";
        if ((drafts["own-desc"] || "").trim() === (value.description || "")) drafts["own-desc"] = "";
      }
      // Request right away: the host accepts an action only shortly after the click.
      if (canAct() && !(await act("eval", "evaluate_target", { keeper_id: doc.id }, undefined, undefined, false, undefined, preStartBinding("eval", doc)))) {
        const e = errs.get("eval");
        if (e && e.gate) errs.set("eval", { message: "Click “Check the docs set” to start." });
      }
      if (sugg) { try { await mutate("suggestions", sugg.id, (v) => { v.status = "picked"; v.updated_at = nowIso(); return v; }); } catch (_) { /* cosmetic */ } }
    });
  }
  function suggestionsSection() {
    const all = [...store.suggestions.values()];
    const open = all.filter((s) => ["open", "saved"].includes(s.value.status || "open")).sort(byCreated);
    const dismissedCount = all.filter((s) => s.value.status === "dismissed").length;
    const picked = all.filter((s) => s.value.status === "picked").sort(byCreated);
    if (!open.length && !picked.length) return dismissedCount ? h("p", { class: "muted small-text", style: "margin-top:14px" }, dismissedCount + " dismissed suggestion" + (dismissedCount === 1 ? "" : "s") + ". Scan again for more.") : null;
    return [
      h("div", { class: "group-title" }, "Suggestions · " + (open.length + picked.length)),
      h("div", { class: "sugg-list" }, open.concat(picked).map(suggestionCard)),
    ];
  }
  async function hasKeeper() {
    let cursor = null;
    const seen = new Set();
    for (let pages = 0; pages < 10; pages++) {
      const page = await cols.keepers.list(cursor ? { limit: 1, cursor } : { limit: 1 });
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
    const t = v.target || {};
    const picked = v.status === "picked";
    const offerKey = "offer:" + s.id;
    const offerAgain = () => {
      if (targetCreatePending() || suggestionRecoveryBusy() || busy.has("own") || [...busy].some((k) => k.startsWith("pick:"))) return;
      return run(offerKey, async () => {
        if (await hasKeeper()) throw new Error("A target already exists; reopen it before changing this suggestion.");
        if (targetCreatePending() || busy.has("own") || [...busy].some((k) => k.startsWith("pick:"))) throw new Error("Wait for the target request to finish first.");
        await mutate("suggestions", s.id, (x) => { if (x.status !== "picked") return null; x.status = "saved"; x.updated_at = nowIso(); return x; });
      });
    };
    return h("div", Object.assign({ class: "card sugg" }, refAttrs("suggestions", s, v.title)),
      h("div", { class: "row" }, picked ? badge("Previously picked", "warn") : v.status === "saved" ? badge("Saved", "accent") : badge("Suggested", "accent")),
      h("div", { class: "t" }, v.title),
      v.description ? inlineMd(v.description) : null,
      t.repo ? h("div", { class: "small-text sub" }, "Docs set: " + t.repo + ((t.docs_paths || []).length ? " (" + t.docs_paths.join(", ") + ")" : "")) : null,
      (v.evidence || []).slice(0, 3).map((e) => h("div", { class: "row small-text muted", style: "flex-wrap:nowrap" },
        h("span", {}, "↳ " + e.title + (e.note ? ": " + e.note : "")), openSessionBtn(e.session_id, "Open"))),
      h("div", { class: "row actions" },
        picked ? h("button", { type: "button", "data-omnigent-requires": "write", disabled: picking || busy.has("reset") || busy.has(offerKey), onclick: offerAgain }, busy.has(offerKey) ? "Restoring…" : "Offer again") : h("button", { type: "button", class: "primary", "data-omnigent-requires": "write", disabled: picking || busy.has(dkey), onclick: () => pick(s) }, busy.has(key) ? "Starting…" : "Keep these current"),
        picked ? null : h("button", { type: "button", "data-omnigent-requires": "write", disabled: picking || busy.has(dkey), onclick: () => run(dkey, () => mutate("suggestions", s.id, (x) => { x.status = "dismissed"; x.updated_at = nowIso(); return x; })) }, busy.has(dkey) ? "Dismissing…" : "Dismiss")),
      errLine(key), errLine(dkey), errLine(offerKey));
  }
  function otherSuggestions() {
    if (ui.demo) return null;
    const rest = [...store.suggestions.values()].filter((s) => ["open", "saved"].includes(s.value.status || "open")).sort(byCreated);
    if (!rest.length) return null;
    return h("div", { style: "margin-top:14px" }, detailsBox("others", "Other suggestions from the scan (" + rest.length + ")", [
      h("p", { class: "sub small-text" }, "This Docs keeper follows one docs set. To keep one of these current, create another Docs keeper from the template and enter it there as your own target."),
      rest.map((s) => h("div", Object.assign({ class: "item" }, refAttrs("suggestions", s, s.value.title)),
        h("div", { class: "t" }, s.value.title), s.value.description ? inlineMd(s.value.description, "sub small-text") : null)),
    ]));
  }

  // ---------- the keeper ----------
  function renderKeeper(k) {
    const v = k.value;
    const keeping = ["active", "paused", "done"].includes(v.stage);
    return [
      h("div", refAttrs("keepers", k, v.title),
        h("div", { class: "row" }, stageBadge(v.stage),
          h("span", { class: "muted small-text" }, v.source === "suggested" ? "Suggested from your sessions" : "Your target"),
          v.updated_at ? h("span", { class: "muted small-text" }, "· updated " + rel(v.updated_at)) : null),
        h("h2", { style: "margin-top:6px" }, v.title),
        v.description ? md(v.description, "sub") : null),
      stepper(v.stage),
      keeping ? renderActive(k) : renderPre(k),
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
  function workableCard(v, collapsed) {
    const f = v.workable;
    if (!f) return null;
    const verdict = { feasible: ["good", "✓", "Workable"], caveats: ["warn", "!", "Workable, with caveats"], not_feasible: ["crit", "✕", "Not workable right now"] }[f.verdict] || ["warn", "?", "Undecided"];
    const iconFor = (s) => h("span", { class: "icon " + s, "aria-hidden": "true" }, s === "pass" ? "✓" : s === "warn" ? "!" : "✕");
    const prs = { yes: "pass", partial: "warn", no: "fail" }[f.prs_listable];
    const paths = { yes: "pass", partial: "warn", no: "fail" }[f.paths_exist];
    const build = { pass: "pass", warn: "warn", fail: "fail", none: "warn" }[f.build];
    const body = [
      h("div", { class: "verdict " + verdict[0] }, h("span", { class: "icon " + (verdict[0] === "good" ? "pass" : verdict[0] === "warn" ? "warn" : "fail") }, verdict[1]), verdict[2]),
      h("ul", { class: "checks" },
        f.prs_listable ? h("li", {}, iconFor(prs || "warn"), h("div", {}, h("div", { class: "t" }, "Merged changes are listable: " + ({ yes: "yes", partial: "partly", no: "no" }[f.prs_listable])), f.prs_note ? h("div", { class: "sub small-text" }, f.prs_note) : null)) : null,
        f.paths_exist ? h("li", {}, iconFor(paths || "warn"), h("div", {}, h("div", { class: "t" }, "The doc paths exist"), f.paths_note ? h("div", { class: "sub small-text" }, f.paths_note) : null)) : null,
        f.build ? h("li", {}, iconFor(build || "warn"), h("div", {},
          h("div", { class: "t" }, "Docs build or lint"),
          h("div", { class: "sub small-text" }, { pass: "It runs.", warn: "It runs with caveats.", fail: "It does not run cleanly.", none: "None found; pages are checked by reading." }[f.build] || ""),
          f.build_note ? h("div", { class: "sub small-text" }, f.build_note) : null)) : null,
        (f.checks || []).map((ck) => h("li", {}, iconFor(ck.status), h("div", {}, h("div", { class: "t" }, ck.label), ck.note ? h("div", { class: "sub small-text" }, ck.note) : null)))),
      (f.reasons || []).length ? [h("h4", {}, f.verdict === "not_feasible" ? "Why not" : "Notes"), h("ul", { class: "small-text" }, f.reasons.map((r) => h("li", {}, r)))] : null,
      (f.unblockers || []).length ? [h("h4", {}, "What would make it workable"), h("ul", { class: "small-text" }, f.unblockers.map((r) => h("li", {}, r)))] : null,
    ];
    if (collapsed) return detailsBox("workable", "Workability", body);
    return h("div", { class: "card" }, h("h3", {}, "Workability"), body);
  }
  function targetCard(v) {
    const t = v.target;
    if (!t || (!t.repo && !(t.docs_paths || []).length && !t.notes)) return null;
    const p = v.plan || {};
    return h("div", { class: "card" }, h("h3", {}, "Docs set"),
      h("dl", { class: "kv" },
        t.repo ? [h("dt", {}, "Repository"), h("dd", {}, t.repo)] : null,
        (t.docs_paths || []).length ? [h("dt", {}, "Paths"), h("dd", {}, h("span", { class: "pages" }, t.docs_paths.join(", ")))] : null,
        t.notes ? [h("dt", {}, "Notes"), h("dd", {}, md(t.notes))] : null,
        fmtInterval(p.cadence_interval_s) ? [h("dt", {}, "Passes"), h("dd", {}, "Every " + fmtInterval(p.cadence_interval_s))] : null,
        p.doc_pr_mode ? [h("dt", {}, "Doc PRs"), h("dd", {}, p.doc_pr_mode === "per_pr" ? "One per source PR" : "Batched per pass", isNum(p.open_pr_cap) ? ", at most " + p.open_pr_cap + " open" : null)] : null,
        isNum(p.drift_cadence_days) ? [h("dt", {}, "Drift sweep"), h("dd", {}, "At least every " + p.drift_cadence_days + (p.drift_cadence_days === 1 ? " day" : " days"))] : null));
  }
  function planBody(v) {
    const p = v.plan || {};
    return [
      p.summary ? h("p", { class: "t" }, p.summary) : null,
      p.markdown ? md(p.markdown) : null,
      (p.cadence_interval_s || p.doc_pr_mode || isNum(p.open_pr_cap) || isNum(p.drift_cadence_days) || p.stale_definition) ? [h("h4", {}, "Settings"),
        h("ul", { class: "small-text" },
          fmtInterval(p.cadence_interval_s) ? h("li", {}, "A pass every " + fmtInterval(p.cadence_interval_s)) : null,
          p.doc_pr_mode ? h("li", {}, (p.doc_pr_mode === "per_pr" ? "One doc PR per source PR" : "Doc PRs batched per pass") + (isNum(p.open_pr_cap) ? ", at most " + p.open_pr_cap + " open at a time" : "")) : null,
          isNum(p.drift_cadence_days) ? h("li", {}, "A drift sweep at least every " + p.drift_cadence_days + (p.drift_cadence_days === 1 ? " day" : " days")) : null,
          p.stale_definition ? h("li", {}, "Stale means: " + p.stale_definition) : null)] : null,
    ];
  }
  // The action already carries the full answer; fit its saved copy within the guard budget.
  function fitFeedback(value, entry) { fitTextList(value, "feedback", entry, 50, RECORD_BUDGET, "The keeper has no room for this note."); }
  function fitResponse(value) { fitTextToBytes(value, value.response, "text", RECORD_BUDGET, "The task has no room to save this answer."); }
  // Runs after the action request went out, so a failure here retries the note only.
  async function addFeedback(k, text, kind, draftId) {
    return saveTextEntry({ text, draftId, drafts, canWrite: client.can("write"), run, key: "fb",
      errorPrefix: "Sent to the agent, but saving the note failed: ", save: () => mutate("keepers", k.id, (v) => {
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
  function changeTargetControl(k) {
    if (ui.confirm === "reset") return confirm("Discard this target" + (k.value.plan ? " and its plan" : "") + "?", "Discard", () => resetTarget(k), discardBlocked());
    return h("button", { type: "button", "data-omnigent-requires": "write", disabled: discardBlocked(),
      onclick: () => { ui.confirm = "reset"; scheduleRender(); } }, busy.has("reset") ? "Discarding…" : "Pick a different target");
  }
  function resetTarget(k) {
    if (discardBlocked()) return;
    let attempted = false;
    let status = k.value.stage === "not_feasible" ? "not_feasible" : "saved";
    return run("reset", async () => {
      const cur = await cols.keepers.get(k.id);
      if (cur) {
        if (!["new", "planned", "not_feasible"].includes(cur.value.stage)) throw new Error("This keeper has already started or is being evaluated; it cannot be discarded.");
        status = cur.value.stage === "not_feasible" ? "not_feasible" : "saved";
        attempted = true;
        await cols.keepers.delete(k.id, { ifVersion: cur.version });
      } else if (!attempted) throw new Error("This target was already deleted.");
      setDeleted("keepers", k.id);
      if (await hasKeeper()) throw new Error("Another target exists; its suggestions were left alone.");
      for (const s of [...live.suggestions.values()]) {
        if (s.value.status !== "picked") continue;
        await mutate("suggestions", s.id, (x) => { if (x.status !== "picked") return null; x.status = status === "not_feasible" ? "dismissed" : status; x.updated_at = nowIso(); return x; });
      }
    });
  }
  function renderPre(k) {
    const v = k.value, out = [];
    const working = workingAction();
    const last = lastTracked("evaluate_target", "revise_plan", "start_keeper");
    if (working) out.push(h("div", { class: "card" }, actionStatus(working[0], { open: working[1] })));
    else if (v.stage === "evaluating") out.push(h("div", { class: "card row sub" }, h("span", { class: "spinner" }), "The agent is checking this docs set…"));
    else if (last && last.status !== "done") out.push(h("div", { class: "card" }, actionStatus(last)));
    out.push(errLine("eval"), errLine("rev"), errLine("go"));
    out.push(mine("tasks", k).filter((t) => !waiting(t)).map((t) => [errLine("resp:" + t.id), errLine("resp:" + t.id + ":a")]));
    const needs = waitingTasks(k);
    if (needs.length) out.push(needsPanel(needs));

    if (v.stage === "new" && !working) {
      const ctxId = "ctx-eval";
      const go = () => act("eval", "evaluate_target", (drafts[ctxId] || "").trim() ? { keeper_id: k.id, context: drafts[ctxId].trim() } : { keeper_id: k.id }, undefined, undefined, false, undefined, preStartBinding("eval", k));
      out.push(h("div", { class: "card stack attn-soft" },
        h("h3", {}, "Next: check whether this can be kept current"),
        h("p", { class: "sub small-text" }, "The agent checks that merged changes are listable through the connected tools, that the doc paths exist, and that any docs build or lint command runs. Then it drafts a plan, or explains why it can't."),
        field(ctxId, { multiline: true, rows: 2, placeholder: "Anything it should know? Repositories, doc paths, commands, review rules (optional)", "data-omnigent-requires": "action" }),
        h("div", { class: "row" },
          h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: busy.has("eval") || busy.has("reset") || unresolved.size > 0, onclick: go }, busy.has("eval") ? "Requesting…" : "Check the docs set"),
          changeTargetControl(k)),
        errLine("reset")));
    }
    out.push(evidenceCard(v));

    if (v.stage === "planned") {
      const fbId = "fb-plan";
      const busyAny = !!working || busy.has("fb") || busy.has("rev") || busy.has("go") || busy.has("reset") || unresolved.size > 0;
      const revise = async () => {
        const text = (drafts[fbId] || "").trim();
        if (!text) { errs.set("rev", { message: "Write some feedback first, or press Go." }); scheduleRender(); return; }
        const params = { feedback: text, keeper_id: k.id };
        if (v.plan && isNum(v.plan.revision)) params.plan_revision = v.plan.revision;
        await act("rev", "revise_plan", params, undefined, () => addFeedback(k, text, "feedback", fbId), false, undefined, preStartBinding("rev", k));
      };
      const go = async () => {
        const text = (drafts[fbId] || "").trim();
        const params = { keeper_id: k.id };
        if (v.plan && isNum(v.plan.revision)) params.plan_revision = v.plan.revision;
        if (text) params.note = text;
        await act("go", "start_keeper", params, undefined, () => addFeedback(k, text || "Go", "go", fbId), false, undefined, preStartBinding("go", k));
      };
      out.push(h("div", { class: "card" + (working ? "" : " attn-soft attn-target") },
        h("div", { class: "row", style: "justify-content:space-between" }, h("h3", {}, "Plan" + (v.plan && v.plan.revision ? " · revision " + v.plan.revision : "")), working || unresolved.size ? null : badge("Waiting for your go", "warn")),
        planBody(v),
        h("h4", {}, "Your call"),
        field(fbId, { multiline: true, rows: 3, placeholder: "Feedback on the plan: cadence, doc PR mode, caps, what counts as stale… (or leave empty and press Go)", "data-omnigent-requires": "action" }),
        h("div", { class: "row", style: "margin-top:8px" },
          h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: busyAny, onclick: go }, busy.has("go") ? "Starting…" : "Go: keep these docs current"),
          h("button", { type: "button", "data-omnigent-requires": "action", disabled: busyAny, onclick: revise }, busy.has("rev") ? "Sending…" : "Revise plan with feedback"),
          changeTargetControl(k)),
        errLine("fb"), errLine("reset")));
    }
    out.push(conversationCard(h, ui.open, scheduleRender, rel, k.id, k.value.feedback, false));
    out.push(h("div", { class: "grid2" }, workableCard(v), targetCard(v)));
    if (v.stage === "not_feasible") {
      const ctxId = "ctx-reeval";
      const reeval = async () => {
        const text = (drafts[ctxId] || "").trim();
        await act("eval", "evaluate_target", text ? { keeper_id: k.id, context: text } : { keeper_id: k.id }, undefined, () => text ? addFeedback(k, text, "context", ctxId) : null, false, undefined, preStartBinding("eval", k));
      };
      out.push(h("div", { class: "card stack", style: "margin-top:14px" },
        h("h3", {}, "Think it can be done?"),
        h("p", { class: "sub small-text" }, "Add what the agent missed, such as a connected tool that lists merged changes, the right doc paths, or the docs build command, and it checks again. Or pick a different target for this Docs keeper."),
        field(ctxId, { multiline: true, rows: 2, placeholder: "e.g. Use the connected Git host's pull request list; the docs lint task is just lint:docs", "data-omnigent-requires": "action" }),
        h("div", { class: "row" },
          h("button", { type: "button", "data-omnigent-requires": "action", disabled: !!working || busy.has("eval") || busy.has("reset") || unresolved.size > 0, onclick: reeval }, "Re-check"),
          changeTargetControl(k)),
        errLine("fb"), errLine("reset")));
    }
    return out;
  }

  // ----- active view -----
  function renderActive(k) {
    const v = k.value, out = [];
    const ctl = openAction("control_keeper");
    const start = openAction("start_keeper");
    const pass = openAction("run_pass");
    const sweep = openAction("run_drift_sweep");
    const control = (command) => act("ctl", "control_keeper", { command });
    const ctlBusy = !!ctl || busy.has("ctl");
    const copied = !!v.owner_space_id && v.owner_space_id !== client.context.app.id;
    const buttons = [];
    if (v.stage === "active") buttons.push(h("button", { type: "button", "data-omnigent-requires": "action", disabled: !!pass || busy.has("pass") || ctlBusy, onclick: () => act("pass", "run_pass", {}) }, pass ? "Running a pass…" : busy.has("pass") ? "Requesting…" : "Run a pass now"));
    if (["active", "paused", "done"].includes(v.stage)) buttons.push(h("button", { type: "button", "data-omnigent-requires": "action", disabled: !!sweep || busy.has("sweep") || ctlBusy, onclick: () => act("sweep", "run_drift_sweep", {}) }, sweep ? "Sweeping…" : busy.has("sweep") ? "Requesting…" : "Check for drift"));
    if (v.stage === "active") buttons.push(h("button", { type: "button", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => control("pause") }, "Pause"));
    if (v.stage === "paused" || (copied && v.stage === "active")) buttons.push(h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => control("resume") }, "Resume"));
    if (v.stage !== "done") buttons.push(ui.confirm === "stop"
      ? confirm("Stop keeping these docs current and wrap up?", "Stop", () => control("stop"), ctlBusy)
      : h("button", { type: "button", class: "danger", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => { ui.confirm = "stop"; scheduleRender(); } }, "Stop"));
    if (v.stage === "done") buttons.push(h("button", { type: "button", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => control("resume") }, "Keep going"));
    const working = pass ? "Running a pass…" : sweep ? "Sweeping for drift…" : ctl ? "Updating the keeper…" : start ? "Setting up the keeper…" : null;
    out.push(h("div", { class: "row", style: "margin-bottom:12px" }, buttons,
      ctl || start || pass || sweep ? actionStatus(ctl || start || pass || sweep, { open: working || "Working…" }) : null,
      v.status_note ? h("span", { class: "sub small-text" }, v.status_note) : null));
    out.push(errLine("ctl"), errLine("pass"), errLine("sweep"), errLine("fb"), errLine("eval"), errLine("rev"), errLine("go"));
    if (copied) out.push(h("div", { class: "notice" }, "Copied from another space. Resume continues the keeper here."));
    out.push(mine("tasks", k).filter((t) => !waiting(t)).map((t) => errLine("resp:" + t.id + ":a")));
    if (v.stage === "done") out.push(h("div", { class: "notice" }, "This keeper is finished. “Keep going” resumes the passes; for a different docs set, create another Docs keeper from the template."));

    const needs = waitingTasks(k);
    if (needs.length) out.push(needsPanel(needs));

    const st = queueStats(k);
    out.push(tiles(st));
    out.push(itemsCard(k, st));
    out.push(h("div", { class: "grid2" }, driftsCard(k, st), tasksCard(k)));
    out.push(conversationCard(h, ui.open, scheduleRender, rel, k.id, k.value.feedback, true));
    out.push(h("div", { style: (k.value.feedback || []).length ? "" : "margin-top:14px" },
      detailsBox("plan", "Plan" + (v.plan && v.plan.revision ? " · revision " + v.plan.revision : ""), [planBody(v)]),
      workableCard(v, true), evidenceCard(v)));
    return out;
  }
  function tiles(st) {
    const cp = st.cp || {};
    const tile = (label, value, note) => h("div", { class: "tile" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value), note ? h("div", { class: "note" }, note) : null);
    return h("div", { class: "tiles" },
      tile("Open items", String(st.open.length), st.mergeReady.length + " merge-ready"),
      tile("Open doc PRs", String(st.prs.length), "Of the plan's cap" + (isNum(st.cap) ? " (" + st.cap + ")" : "")),
      tile("Drift findings", String(st.openDrifts.length), st.drifts.length + " recorded in total"),
      tile("Checkpoint", cp.last_pr || "None yet", cp.since ? "Checked " + rel(cp.since) : "The next pass sets it"));
  }
  function itemsCard(k, st) {
    const pri = { checking: 0, drafting: 1, doc_pr_open: 2, in_review: 3, merge_ready: 4, no_change: 8, merged: 9, dismissed: 10 };
    const ord = (a, b) => ((pri[a.value.status] === undefined ? 9 : pri[a.value.status]) - (pri[b.value.status] === undefined ? 9 : pri[b.value.status])) || (b.updatedAt || "").localeCompare(a.updatedAt || "");
    const active = st.items.filter((x) => x.value.open).sort(ord);
    const finished = st.items.filter((x) => !x.value.open).sort(ord);
    const counts = {};
    for (const x of st.items) counts[x.value.status] = (counts[x.value.status] || 0) + 1;
    const row = (x) => {
      const v = x.value, sx = ITEM[v.status] || [v.status, ""];
      return h("div", Object.assign({ class: "item" }, refAttrs("items", x, v.title)),
        h("div", { class: "row" }, badge(sx[0], sx[1]),
          h("span", { class: "t" }, v.title),
          h("span", { class: "muted small-text", style: "margin-left:auto" }, v.source_pr + (v.merged_at ? " · merged " + rel(v.merged_at) : ""))),
        v.change_summary ? h("div", { class: "sub small-text" }, v.change_summary) : null,
        (v.affected_pages || []).length ? h("div", { class: "pages" }, v.affected_pages.join(", ")) : null,
        v.doc_pr ? h("div", { class: "small-text sub" }, "Doc PR: " + v.doc_pr) : null,
        v.note && !v.open ? h("div", { class: "muted small-text" }, v.note) : null,
        v.open && !v.pr_open ? h("div", { class: "row", style: "margin-top:6px" },
          ui.confirm === "dis:" + x.id
            ? confirm(dismissPrompt("item", x), "Dismiss", () => dismissItem(x), busy.has("dis:" + x.id) || approvalInFlight("item_id", x))
            : h("button", { type: "button", class: "small", "data-omnigent-requires": "write", disabled: busy.has("dis:" + x.id) || approvalInFlight("item_id", x), title: "Skip this source PR in later passes", onclick: () => { ui.confirm = "dis:" + x.id; scheduleRender(); } }, busy.has("dis:" + x.id) ? "Dismissing…" : "Dismiss")) : null,
        errLine("dis:" + x.id));
    };
    const summary = Object.entries(counts).map(([kk, n]) => n + " " + ((ITEM[kk] || [kk])[0]).toLowerCase()).join(" · ");
    return h("div", { class: "card" },
      h("h3", {}, "Queue"),
      h("p", { class: "muted small-text" }, summary || "No merged changes recorded yet. The next pass adds one item per merged pull request."),
      active.map(row),
      finished.length ? detailsBox("finished-items", "Finished (" + finished.length + ")", finished.map(row), "") : null);
  }
  function driftsCard(k, st) {
    const ord = (a, b) => (b.updatedAt || "").localeCompare(a.updatedAt || "");
    const open = st.drifts.filter((x) => x.value.open).sort(ord);
    const finished = st.drifts.filter((x) => !x.value.open).sort(ord);
    const row = (x) => {
      const v = x.value, sx = DRIFT[v.status] || [v.status, ""];
      return h("div", Object.assign({ class: "item" }, refAttrs("drifts", x, v.page)),
        h("div", { class: "row" }, badge(sx[0], sx[1]), h("span", { class: "t pages" }, v.page),
          h("span", { class: "muted small-text", style: "margin-left:auto" }, rel(v.updated_at || x.updatedAt))),
        v.finding ? md(v.finding, "small-text") : null,
        v.doc_pr ? h("div", { class: "small-text sub" }, "Doc PR: " + v.doc_pr) : null,
        v.open && !v.pr_open ? h("div", { class: "row", style: "margin-top:6px" },
          ui.confirm === "disd:" + x.id
            ? confirm(dismissPrompt("finding", x), "Dismiss", () => dismissDrift(x), busy.has("disd:" + x.id) || approvalInFlight("drift_id", x))
            : h("button", { type: "button", class: "small", "data-omnigent-requires": "write", disabled: busy.has("disd:" + x.id) || approvalInFlight("drift_id", x), onclick: () => { ui.confirm = "disd:" + x.id; scheduleRender(); } }, busy.has("disd:" + x.id) ? "Dismissing…" : "Dismiss")) : null,
        errLine("disd:" + x.id));
    };
    return h("div", { class: "card" },
      h("h3", {}, "Drift"),
      h("p", { class: "muted small-text" }, "Pages the sweep flagged as no longer matching the code."),
      open.length ? open.map(row) : h("p", { class: "muted small-text" }, "Nothing flagged."),
      finished.length ? detailsBox("finished-drifts", "Finished (" + finished.length + ")", finished.map(row), "") : null);
  }
  // An approval or answer for this record that is unsent or unresolved must not be bypassed.
  function approvalInFlight(kind, x) {
    return mine("tasks", theKeeper()).some((t) => t.value[kind] === x.id &&
      (busy.has(answerLock("resp:" + t.id + ":a", taskQuestion(t.value))) ||
        unresolvedAnswers.has("resp:" + t.id + ":a")));
  }
  // Dismissing a record withdraws its open questions (see the guide); the count in the
  // confirmation comes from the page's snapshot and is informational only.
  function openQuestionCount(kind, x) {
    return mine("tasks", theKeeper()).filter((t) => t.value[kind] === x.id && waiting(t)).length;
  }
  function dismissPrompt(noun, x) {
    const n = openQuestionCount(noun === "item" ? "item_id" : "drift_id", x);
    return n === 0
      ? "Dismiss this " + noun + "?"
      : "Dismiss this " + noun + "? This also withdraws its " + n + " open question" + (n === 1 ? "" : "s") + ".";
  }
  function dismissItem(x) {
    return run("dis:" + x.id, () => mutate("items", x.id, async (v) => {
      if (!v.open) return null;
      // The displayed item may be stale: the loop may have opened its doc PR meanwhile.
      if (v.pr_open) throw new Error("Its doc pull request is now open, so it cannot be dismissed.");
      v.status = "dismissed"; v.open = false; v.pr_open = false; v.updated_at = nowIso();
      return v;
    }));
  }
  function dismissDrift(x) {
    return run("disd:" + x.id, () => mutate("drifts", x.id, async (v) => {
      if (!v.open) return null;
      // The displayed drift may be stale: its fix may have opened a doc PR meanwhile.
      if (v.pr_open) throw new Error("Its doc pull request is now open, so it cannot be dismissed.");
      v.status = "dismissed"; v.open = false; v.updated_at = nowIso();
      return v;
    }));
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
    if (questionSuppressed(t)) {
      errs.set(key, { message: "Its record was dismissed or removed; the question was withdrawn." });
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
            adopt: (current2) => adoptAnswer(t, question, response, current2), questionOf: taskQuestion,
            questionChanged: (current2) => questionChanged(t.id, question, current2), now: nowIso,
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

export const DOCS_KEEPER_HTML = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="omnigent-template" content="docs-keeper">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Docs keeper</title>
<style>${PAGE_STYLE}</style>
</head>
<body>
${PAGE_BODY}
<script>${PAGE_SCRIPT}</script>
</body>
</html>
`;

export const DOCS_KEEPER_GUIDE = [
  "# Docs keeper",
  "",
  "One docs set per Docs keeper: after merges, update the pages each change made stale, open doc PRs, and flag pages that no longer match the code.",
  "",
  "## Single-owner keeper",
  "",
  "Before Go, in stage `new`, `evaluating`, `planned` or `not_feasible` with no owner recorded, the receiving space session handles answers itself. `start_keeper` conditionally sets `active`, `owner_session_id` and `owner_space_id`. Once `owner_session_id` is set, only that session controls the keeper: its passes, sweeps and task answers. Check `sys_session_get_info` and ownership; if missing or different, or the loop is another session's, refuse without starting a loop, doing work or cancelling timers; only the owner replaces its own ended loop. A delayed `evaluate_target` or `revise_plan` re-checks the stage after reading: past planning, change nothing and report `done` that it is already running; pause or stop it first. Re-check after any conflict.",
  "",
  "This is agent-side guidance, not server-enforced: another editor's page records their answer briefly, and a write after cleanup can remain. On refusal, remove a response only if its nonempty `response.answer_id` equals `params.answer_id` (`if_version`, others alone); without a matching ID, do not clear one. Report `done`: only the person who started the keeper can answer.",
  "",
  "If `owner_space_id` is set and differs from this space's ID, this keeper was copied; adopt it before handling an action. Never message the source's loop; clear `schedule_timer_id` and `stall_timer_id` without calling sys_timer_cancel (the source's). Repair copied tasks with `if_version`: clear their source `session_id`, move `running` tasks to `todo` with a note, and make a `merge` task waiting on a doc pull request `blocked` with `ask` and options: drive it here, or leave it to the original keeper. Every open doc pull request on a copied item or drift needs the same decision, recorded in its `note`. The adopted copy stays `paused`; a pass runs only after Resume. Then set `owner_session_id` to this session and `owner_space_id` to this space using `if_version`, clear both timer IDs, and if it was `active` set `paused` with agent `feedback` and a `status_note` saying it was copied and Resume continues here; re-read on conflict and stop if another session claimed it; in the same space a non-owner still refuses, and missing `owner_space_id` alone is not proof of a copy. Resume starts this space's loop and timers; Pause or Stop need no source loop.",
  "",
  "## Flow",
  "",
  "1. No `keepers` record: the page asks which docs should stay current. `scan_sessions` fills `suggestions`; the person picks one or names their own. Either way the page creates the `keepers` record (stage `new`) and requests `evaluate_target`.",
  "2. `evaluate_target`: stage `evaluating`, then `planned` or `not_feasible`.",
  "3. `planned`: the person sends feedback (`revise_plan`) or says go (`start_keeper`).",
  "4. `active`, `paused` and `done`, changed through `control_keeper`.",
  "",
  'Before go, the person can discard the target ("Pick a different target"): the page deletes the `keepers` record — items, drifts and tasks with it — restoring its suggestion to `saved` (or `dismissed` if not workable). An action about the old target is moot.',
  "",
  "## Checking the docs set",
  "",
  "Judge, investigating read-only (the tools, the repository, the docs):",
  "",
  "1. Merged changes are listable: a connected tool lists merged pull requests with merge times; name it in `workable.prs_note`.",
  "2. The doc paths exist: the named docs directory, feature maps, runbooks and READMEs.",
  "3. A docs build or lint command runs, if one exists; if none, say so (`build` `none`).",
  "",
  "Write `workable`: verdict (`feasible`, `caveats` or `not_feasible`), the three checks with notes, `checks`, and `reasons`; without a way to list merged changes or docs to update, fill `unblockers` and set `not_feasible`. Otherwise write `plan`: summary; markdown with what a pass does and never touches; `cadence_interval_s` (default 86400; the server refuses under 120 or over 1,000,000 seconds), `doc_pr_mode` (`per_pr` unless told otherwise), `open_pr_cap` (default 5, at most 8), `drift_cadence_days` (default 7), `stale_definition` (what makes a page stale), revision. Set stage `planned`.",
  "",
  'On the first check, rename a still-"Docs keeper" space to "Docs keeper: <docs set>" with `sys_space_rename` (under 60 characters).',
  "",
  "## Collections",
  "",
  "- `keepers`: at most one record (rule `one_keeper`); this is the keeper. `target`, `workable` and `plan` as above; `checkpoint` (`last_pr`, `since`, `note`): none at first — the first pass covers from the person's starting point, else the last week. Work oldest first, in batches sized to the caps; advance it only when every merged pull request up to it has an item past `checking`. `feedback` (the conversation: feedback, go and context from the person, agent from you; keep at most 50, fitting 26,624 bytes within the 30,720-byte guard), `evidence` (sessions), `status_note` (a live status), `owner_session_id`/`owner_space_id` (owning session and space), `schedule_timer_id`/`stall_timer_id` (the two timers).",
  "- `suggestions`: candidate docs sets from `scan_sessions` (title, description, evidence, target); `status` is `open`, `picked`, `dismissed`, or `saved` (not open); at most 30 open and 100 total, deleting the oldest dismissed before scanning as needed.",
  "- `items`: one record per merged source pull request. `source_pr` identifies it (skip one that already has an item). Status `checking`, `drafting`, `doc_pr_open`, `in_review` or `merge_ready`, then `merged`, `no_change` (`note` says why) or `dismissed`. Keep `open` true for the first five statuses and `pr_open` while a doc PR is open; the server counts by these fields. `affected_pages` lists the touched pages (at most 20); `doc_pr` the PR. At most 30 open, 8 with `pr_open` true (the plan's `open_pr_cap`), and 150 total; before creating, delete the oldest finished records — never one newer than the checkpoint or one that still has a waiting task. The 8-record limits are separate for items and drifts, so the combined total the plan's cap promises depends on you; each item of a batched pull request takes its own slot.",
  "- `drifts`: one per flagged page (`page`, `finding`), status `flagged`, `fixing`, then `resolved` or `dismissed`. Keep `open` true for `flagged` and `fixing`, and `pr_open` while its fix PR is open (counted like an item's). `note` holds short remarks, such as a copied PR's decision. At most 30 open, 8 with `pr_open`, and 100 total; before sweeping, delete the oldest finished findings.",
  '- `tasks`: work items with status todo, running, needs_approval, needs_input, blocked, done, failed or skipped. Keep each task at most 20,480 UTF-8 bytes before its response (26,624 after). A `blocked` task with no response asks how to unblock it. Link it to its item or drift (`item_id`/`drift_id`); set `session_id` to the working session. A `merge` task takes one doc pull request to merged. Dismissing a record withdraws its open questions and approvals; nothing waits on a dismissed record. The loop skips its unanswered, `todo` and `running` tasks (`skipped`, "withdrawn: its record was dismissed"), stops their workers, never acts on such an approval, and retires a task created or reopened against a dismissed or finished record the same way. Hidden and refused: do no work for a question whose item or drift is dismissed, finished, or unlinked by retention — which skips a record\'s unanswered tasks ("withdrawn: its record was removed") and never deletes one with a waiting task. `kind` binds a task: `docs_update`, `merge` and `review` to an item, `drift_fix` to a drift, `sweep`/`other` to the space; a kind-named record without its link is orphaned, and the loop skips it.',
  "",
  "",
  ...waitingOnPersonGuide({
    additionalWaitingClause: '; a `planned` keeper shows "Plan waiting for your go"',
    afterQuestionCheck: "After Go, the loop and worker repeat this check before acting. ",
    legacyAnswerQualifier: "after Go when",
    preStartAnswer:
      "For a pre-start answer, require the matching `answer_id`, apply it to the check or plan (bumping the revision if changed), and move the task on without a loop. Re-read the keeper first; after Go, follow the owner and loop rules. ",
  }),
  "## Running a pass",
  "",
  "1. Read the keeper's `checkpoint`. List the merged pull requests since it (read-only), oldest first. Record a bounded batch of the oldest uncovered ones (`checking`, up to the caps), first deleting finished items behind the checkpoint; when the batch is past `checking`, advance the checkpoint over it. Oldest first keeps finished history trimmable, so the caps never stall.",
  "2. For each `checking` item, read the change against the docs set: set `no_change` with a note, or move to `drafting` — update the stale pages on a branch, list them in `affected_pages`, add a `change_summary`.",
  "3. Open doc pull requests as the plan says — one per source PR, or batched per pass — linking each item's `doc_pr` and setting `doc_pr_open` and `pr_open`. Stay inside the plan's `open_pr_cap`, counting items and drifts with `pr_open` (a batched PR takes one slot per item).",
  "4. Drive each doc pull request through review and CI: watch checks and reviews, fix failures, address review comments, push, ask for another review, until approved and green, then set that item `merge_ready`. A doc pull request is not done when it is opened.",
  "5. Merging waits for the person: a `needs_approval` task of kind `merge` asks to merge the doc pull request. On approve, merge it, set the item `merged` with `pr_open` and `open` false, and mark the task done. A review question for the person is a `needs_input` task; deleting or retiring a page needs approval.",
  "6. Keep `status_note` and `updated_at` current.",
  "",
  "Never mark an item `merged` or `dismissed` while its doc pull request is unmerged, and never merge without an approved `merge` task. While an item waits, note what for. The hourly stall check wakes this work; each firing moves every waiting doc pull request and item on.",
  "",
  "## Drift sweeps",
  "",
  "Drift sweeps run inside a pass, needing no timer; when the plan's drift cadence is due (alongside a pass), sweep for pages that no longer match the code — removed files, flags, commands, defaults, renamed interfaces, dead steps. New findings become `drifts` records (`flagged`).",
  "",
  "Fix the clear ones: move to `fixing`, update the page on a doc branch, and fold the fix into a doc pull request (`doc_pr`, `pr_open` true). Unsure how to fix a page, or whether to keep it? Ask with a `needs_input` task linked to the drift and `options` — fix it, keep as-is, remove the page (approval needed), or dismiss.",
  "",
  "## Schedules and stalls",
  "",
  "The space session owns two repeating timers, and both belong to it — never to the loop.",
  "",
  "- On Go or Resume, set the schedule timer with sys_timer_set using the plan's `cadence_interval_s`, `repeat` true, saving its `timer_id` in `schedule_timer_id`. A timer wakes this space session, not the loop: on a firing, start one pass via the loop (sys_session_send, without overlap). If sys_timer_set is absent, refuses the interval (under 120 or over 1,000,000 seconds), or reports `durable` false, the schedule is not durable: say so in `status_note`, ask how passes should run; do not pretend a schedule exists.",
  "- The hourly stall check works as the next section says; set it on Go or Resume too, and on Pause or Stop cancel both timers (sys_timer_cancel) and clear both timer IDs.",
  "",
  ...checkingForStallsGuide({
    templateName: "Docs keeper",
    coordinator: "loop",
    workUnit: "keeper",
    startCondition: "starts or resumes",
    stopCondition: "is paused, stopped or done",
    staleSigns:
      "`checking` or `drafting` items without an update for an hour, doc pull requests whose checks or reviews progressed or stalled, drift findings flagged but untouched",
  }),
  ...workingInParallelGuide({
    coordinator: "loop",
    sharedRecords: "`items`, `drifts` and the `keepers` record",
    workerIntro:
      "While a pass runs, split independent changes or pages across subagents or child sessions, each with a task whose `session_id` is that session.",
    coordinationNote: ", so no item is lost to two writers",
    additionalBullets: [
      "One doc pull request has one writer: batch its pages or hand it to one worker, so pushes do not overwrite each other.",
      "Work oldest first in bounded batches; advance the checkpoint only when a batch's items are settled, so an interrupted pass skips nothing.",
    ],
    explainDirectChildren: false,
  }),
  "## Conventions",
  "",
  "- Write ISO 8601 UTC timestamps in `at`/`updated_at`.",
  "- Read a record right before replacing it, and retry conflicts with `if_version`.",
  "- Keep every record within 26,624 serialized UTF-8 bytes (the 30,720-byte guard); thin oldest finished records first.",
].join("\n");

export const DOCS_KEEPER_REVISION: CreateSpaceRevisionRequest = {
  html: DOCS_KEEPER_HTML,
  sdk_version: 1,
  capabilities: ["data.read", "data.write"],
  collections: {
    [DOCS_KEEPER_KEEPERS_COLLECTION]: DOCS_KEEPER_KEEPER_SCHEMA,
    [DOCS_KEEPER_SUGGESTIONS_COLLECTION]: DOCS_KEEPER_SUGGESTION_SCHEMA,
    [DOCS_KEEPER_ITEMS_COLLECTION]: DOCS_KEEPER_ITEM_SCHEMA,
    [DOCS_KEEPER_DRIFTS_COLLECTION]: DOCS_KEEPER_DRIFT_SCHEMA,
    [DOCS_KEEPER_TASKS_COLLECTION]: DOCS_KEEPER_TASK_SCHEMA,
  },
  guide: DOCS_KEEPER_GUIDE,
  constraints: [
    {
      name: "one_keeper",
      kind: "max_records",
      collection: DOCS_KEEPER_KEEPERS_COLLECTION,
      max: 1,
      message:
        "This Docs keeper already has a target. Create another Docs keeper from the template for a different docs set.",
    },
    {
      name: "open_suggestions",
      kind: "max_records",
      collection: DOCS_KEEPER_SUGGESTIONS_COLLECTION,
      max: 30,
      where: { status: "open" },
      message: "There are already 30 open suggestions. Dismiss some before scanning again.",
    },
    {
      name: "retained_suggestions",
      kind: "max_records",
      collection: DOCS_KEEPER_SUGGESTIONS_COLLECTION,
      max: 100,
      message:
        "Suggestion history is full. Remove old dismissed suggestions before scanning again.",
    },
    {
      name: "open_items",
      kind: "max_records",
      collection: DOCS_KEEPER_ITEMS_COLLECTION,
      max: 30,
      where: { open: true },
      message:
        "There are already 30 open items. Finish or dismiss some before recording more merged changes.",
    },
    {
      name: "open_doc_prs",
      kind: "max_records",
      collection: DOCS_KEEPER_ITEMS_COLLECTION,
      max: 8,
      where: { pr_open: true },
      message:
        "There are already 8 items with an open doc pull request. Resolve merge approvals or wait for merges before opening another.",
    },
    {
      name: "retained_items",
      kind: "max_records",
      collection: DOCS_KEEPER_ITEMS_COLLECTION,
      max: 150,
      message:
        "Item history is full. Delete old finished items before recording more merged changes.",
    },
    {
      name: "open_drift_prs",
      kind: "max_records",
      collection: DOCS_KEEPER_DRIFTS_COLLECTION,
      max: 8,
      where: { pr_open: true },
      message:
        "There are already 8 open doc pull requests. Resolve merge approvals or wait for merges before opening another.",
    },
    {
      name: "open_drifts",
      kind: "max_records",
      collection: DOCS_KEEPER_DRIFTS_COLLECTION,
      max: 30,
      where: { open: true },
      message:
        "There are already 30 open drift findings. Resolve or dismiss some before sweeping again.",
    },
    {
      name: "retained_drifts",
      kind: "max_records",
      collection: DOCS_KEEPER_DRIFTS_COLLECTION,
      max: 100,
      message: "Drift history is full. Delete old finished findings before recording more.",
    },
    {
      name: "item_keeper",
      kind: "reference",
      collection: DOCS_KEEPER_ITEMS_COLLECTION,
      field: "keeper_id",
      target: DOCS_KEEPER_KEEPERS_COLLECTION,
      on_delete: "cascade",
      message: "An item must belong to the keeper.",
    },
    {
      name: "drift_keeper",
      kind: "reference",
      collection: DOCS_KEEPER_DRIFTS_COLLECTION,
      field: "keeper_id",
      target: DOCS_KEEPER_KEEPERS_COLLECTION,
      on_delete: "cascade",
      message: "A drift finding must belong to the keeper.",
    },
    {
      name: "task_keeper",
      kind: "reference",
      collection: DOCS_KEEPER_TASKS_COLLECTION,
      field: "keeper_id",
      target: DOCS_KEEPER_KEEPERS_COLLECTION,
      on_delete: "cascade",
      message: "A task must belong to the keeper.",
    },
    {
      name: "task_item",
      kind: "reference",
      collection: DOCS_KEEPER_TASKS_COLLECTION,
      field: "item_id",
      target: DOCS_KEEPER_ITEMS_COLLECTION,
      on_delete: "unset",
    },
    {
      name: "task_drift",
      kind: "reference",
      collection: DOCS_KEEPER_TASKS_COLLECTION,
      field: "drift_id",
      target: DOCS_KEEPER_DRIFTS_COLLECTION,
      on_delete: "unset",
    },
  ],
  actions: [
    {
      name: "scan_sessions",
      description:
        "Suggest docs sets for this Docs keeper from the person's recent sessions: list them with " +
        "sys_session_list (about the last 2 weeks, at most 30, preferring the project of this space's " +
        "session; skip this space's own sessions) and read only a little of each: its title, its journal " +
        "when that is available, else its last few messages with sys_session_get_history. Look for " +
        "repositories whose docs, feature maps, runbooks or READMEs recent changes keep making stale: " +
        "doc updates folded into feature PRs, comments about outdated pages, runbook steps that no " +
        "longer run. If params.hint is set, focus on it. Create up to 5 `suggestions` records with " +
        "status `open`: a short title naming the repository and its docs set, a description of what " +
        "drifts and why it matters, a draft `target` (repo, docs_paths) when it is obvious, and " +
        "`evidence` (session_id, session title, a one-line note). Skip anything matching an existing " +
        "suggestion (any status) or the `keepers` record. Before creating suggestions, delete the " +
        "oldest dismissed records as needed to keep at most 100 total; retain the rest for " +
        "deduplication. Create no more than the available slots under the 30-open and 100-total " +
        "limits. Otherwise read only: do not change code, edit docs, or touch `keepers`. Summary: " +
        "one line per suggestion, or why nothing promising turned up. Read sessions in parallel where you can.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: { hint: text(500) },
      },
    },
    {
      name: "evaluate_target",
      description:
        "Decide whether this Docs keeper's target (its one `keepers` record) can be kept current, then " +
        'draft a plan or explain why not, as the guide\'s "Checking the docs set" section says. If ' +
        "params.keeper_id is present and does not match the current keeper, leave it unchanged, append " +
        "agent feedback that the target changed since this context was written, and report `done` asking " +
        "the person to review the current target and send the context again. If no keeper exists, report " +
        '`failed` with the summary "No target picked yet." If keeper_id is absent, behave as before. Set ' +
        "stage `evaluating` first using sys_space_records with `if_version` (SDK `ifVersion`); use " +
        "conditional writes for the results too, re-read and re-check keeper_id after conflicts before " +
        "applying changes. Read the keeper before writing: if its stage has moved past planning " +
        "(`active`, `paused` or `done`), change nothing and report `done` that it is already running; " +
        "pause or stop it first. Re-check the stage after any conditional-write conflict, before " +
        "retrying. Investigate read-only: confirm merged pull requests are listable through a " +
        "connected tool (name it in prs_note), the doc paths exist, and any docs build or lint command " +
        "runs. Do not change code, edit docs, or run anything against shared environments. Write " +
        "`workable`; then either set stage `not_feasible` with `reasons` and `unblockers`, or write " +
        "`plan` (cadence_interval_s, doc_pr_mode, open_pr_cap, drift_cadence_days, stale_definition, " +
        "revision) and set stage `planned`. params.context is extra information from the person: take it " +
        "into account and add a `feedback` entry (kind `agent`) saying what it changed. Summary: the " +
        "verdict in one sentence, plus the plan's summary or the main blocker. Ignore params.request_id.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: { context: text(4000), request_id: id(100), keeper_id: id(100) },
      },
    },
    {
      name: "revise_plan",
      description:
        "The person gave params.feedback on the plan (the page also appends it to the keeper's " +
        "`feedback`). If params.keeper_id or params.plan_revision is given and does not match the " +
        "current keeper or plan, leave the plan unchanged, append agent `feedback` that the plan changed " +
        "since this feedback was written, and report `done` asking the person to review the current plan " +
        "and send the feedback again. Check each supplied binding; if both are missing, behave as " +
        "before. Read the keeper before writing: if its stage has moved past planning (`active`, " +
        "`paused` or `done`), change nothing and report `done` that it is already running; pause or " +
        "stop it first. Apply the revision via sys_space_records using `if_version` (SDK `ifVersion`); " +
        "on conflict re-read and re-check the binding and the stage before retrying. Revise `plan` (increment its " +
        "revision), and `target` and `workable` as needed. Keep stage `planned`, or set `not_feasible` " +
        "with reasons if the feedback shows the docs set cannot be kept current. Append a `feedback` " +
        "entry of kind `agent` that says briefly what changed. Do not start keeping. Summary: what " +
        "changed. Ignore params.request_id; it identifies the request.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["feedback"],
        properties: {
          feedback: text(4000),
          request_id: id(100),
          keeper_id: id(100),
          plan_revision: { type: "number", minimum: 1 },
        },
      },
    },
    {
      name: "start_keeper",
      description:
        "The person said go; params.note is optional. Read the keeper and plan: if both params.keeper_id " +
        "and params.plan_revision are present and either does not match, do not start; leave the stage " +
        "planned, append agent feedback that the plan changed, and report `done`: 'The plan changed " +
        "before it was approved; review it and press Go again.' If either parameter is missing, behave " +
        "as before. If `owner_space_id` is set and differs from this space, adopt the copy as the guide " +
        "says. Get this session ID with sys_session_get_info; refuse if `owner_session_id` names " +
        "another. Check stage `planned` and the same revision, then set `active`, `owner_session_id` to " +
        "this ID and `owner_space_id` to this space via sys_space_records using `if_version` (SDK " +
        "`ifVersion`); on conflict re-read and recheck rather than starting a changed plan. Start a " +
        "child session (sys_session_create) with the space ID, plan and guide. Record it as this " +
        "action's session and report `done` once the loop exists. Then, in this session and not the loop " +
        'session, set both timers with sys_timer_set as the guide\'s "Schedules and stalls" section ' +
        "says: the pass schedule from the plan's cadence_interval_s and the hourly stall check, so a " +
        "stalled pass is noticed and restarted. The person approved the plan, not every step: opening " +
        "doc pull requests is allowed, but merging one, deleting or retiring a page, and anything " +
        "touching shared or production systems need a `needs_approval` task and respond_to_task. A doc " +
        "pull request is done only once it is reviewed, green and merged, as the guide's \"Running a " +
        'pass" section says. Run independent changes or pages in parallel through subagents or child ' +
        'sessions whenever you can, as the guide\'s "Working in parallel" section says. Summary: what ' +
        "the loop does first. Ignore params.request_id.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: {
          note: text(4000),
          request_id: id(100),
          keeper_id: id(100),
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
        "to owner_session_id and follow the guide's owner checks. If refused, do not act or " +
        "cancel timers; if nonempty response.answer_id equals params.answer_id, remove only " +
        "that response using `if_version`; re-read on conflict, leave other responses alone, and " +
        "report `done`: only the person who started the keeper can answer. If its item or drift is dismissed, " +
        "finished or unlinked, do no work; report `done` that the record was dismissed or removed. Reject if params has asked_at " +
        "but the task does not, or the reverse; reject differing asked_at values or question " +
        "digests. When both are absent, require params.question to match the digest in the guide. Leave the task waiting, add nothing to it and report `done`. For pre-start if " +
        "params.answer_id is missing, do not act. Before forwarding or acting, if the task waits without a response, " +
        "write decision, text and answer_id via sys_space_records with `if_version` (SDK `ifVersion`); re-read on " +
        "conflict. Act only if nonempty response.answer_id equals params.answer_id, or after Go a legacy response " +
        "has no answer_id and its decision and text match. Otherwise report `done`: 'That question was already answered.' " +
        "Re-read the keeper; if Go set an owner, apply the owner checks and route through the loop. For pre-start " +
        "apply the answer to the check or plan, bump its revision if changed, and move the task on; do not " +
        "start keeping. After Go send the task ID and answer to the loop session with sys_session_send (asked_at, " +
        "question, answer_id); the loop relays it to the worker; both recheck. Do not " +
        "send directly to the task's session. If sending says it is not this session's child, apply the same ID-only " +
        "cleanup; see guide for blocked task.",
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
      name: "control_keeper",
      description:
        "Change the keeper's state. If `owner_space_id` is set and differs from this space, adopt as the guide says " +
        "before handling the command. For an adopted copy, Pause or Stop needs no loop; Resume starts a new " +
        "loop and timers here. Otherwise compare this session ID (sys_session_get_info) to the keeper's " +
        "owner_session_id; if a loop exists, verify it is this session's child. If ownership is missing or " +
        "different, or the loop is another session's, you must not start a new loop, carry out the work or " +
        "cancel its timers; report `done` that only " +
        "the person who started the keeper can control it from their own space session. " +
        "Only the owner may replace its own ended loop; a send refusal is not proof it ended. If sending " +
        "says the loop is not this session's child, do not change state or cancel timers; report the same " +
        "owner-only message. `pause`: " +
        "tell the local loop, if any, to stop after its current step, then set " +
        "stage `paused`. `resume`: set stage `active` and continue the passes (start a new loop session if " +
        "the old one ended); for a `done` keeper this means keeping the docs current again. `stop`: stop the " +
        "local loop if any, mark open tasks `skipped`, set stage `done`, and write `status_note` with the final " +
        "state: the checkpoint, the open doc pull requests and flagged drifts left behind, and how to resume. " +
        "Pause and stop cancel both timers (sys_timer_cancel) and clear both timer IDs; resume sets them " +
        'again, as the guide\'s "Schedules and stalls" section says. Summary: the new state.',
      params: {
        type: "object",
        additionalProperties: false,
        required: ["command"],
        properties: { command: oneOf("pause", "resume", "stop") },
      },
    },
    {
      name: "run_pass",
      description:
        'Run one pass now, as the guide\'s "Running a pass" section says. If `owner_space_id` is set and ' +
        "differs from this space, adopt the copy as the guide says first. Verify this session owns the " +
        "keeper and the loop is its child; refuse a non-owner without doing work or cancelling timers. " +
        "Send the pass to the loop with sys_session_send; if there is no loop, do the pass in this " +
        "session. Never run two passes at once: if one is already running (an open pass action or a " +
        "loop busy with the last one), report `done` that a pass is already in progress and change " +
        "nothing. The pass reads the checkpoint and records the oldest uncovered merged pull " +
        "requests first, in a bounded batch (deleting finished items behind the checkpoint and " +
        "advancing the checkpoint once its items are past `checking`); it then updates stale pages, opens or advances doc " +
        "pull requests within the plan's open_pr_cap, drives them toward merge-ready, and asks with a " +
        "`merge` `needs_approval` task before merging any of them. Merging, deleting or retiring a page, " +
        "and anything touching shared or production systems wait for approval. Advance the checkpoint " +
        "only when every merged pull request up to it has an item no longer `checking`. Summary: items added or advanced, " +
        "doc pull requests opened or moved, and the new checkpoint. Ignore params.request_id.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: { request_id: id(100) },
      },
    },
    {
      name: "run_drift_sweep",
      description:
        'Run one drift sweep now, as the guide\'s "Drift sweeps" section says. If `owner_space_id` is set ' +
        "and differs from this space, adopt the copy as the guide says first. Verify this session owns " +
        "the keeper and the loop is its child; refuse a non-owner without doing work or cancelling " +
        "timers. Send the sweep to the loop with sys_session_send; if there is no loop, do the sweep in " +
        "this session. Never run two sweeps at once: if one is already running, report `done` that a " +
        "sweep is already in progress and change nothing. The sweep reads the docs set against the code " +
        "and records one `drifts` record per page that no longer matches it (deleting the oldest " +
        "finished findings first), fixes the clear ones on a doc branch, and asks with a `needs_input` " +
        "task linked to the drift when it is unsure how to fix a page or whether to keep it. Deleting a " +
        "page waits for approval. Summary: " +
        "findings flagged, fixed or asked about. Ignore params.request_id.",
      params: {
        type: "object",
        additionalProperties: false,
        properties: { request_id: id(100) },
      },
    },
  ],
};
