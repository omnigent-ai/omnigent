// One production A/B experiment per space. The page renders records; the space session
// executes the guide. Draft plans never authorize flag changes.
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

export const AB_TESTER_MAX_CADENCE_HOURS = 277;

export const AB_TESTER_PLAN_BUDGET = 7 * 1024;
export const AB_TESTER_RECORD_BUDGET = 26 * 1024;
export const AB_TESTER_CHILD_RECORD_BUDGETS = {
  series: 26 * 1024,
  tasks: 26 * 1024,
  task_before_response: 20 * 1024,
} as const;
export const AB_TESTER_RECORD_RESERVES = {
  description: 2048,
  evidence: 1536,
  feasibility: 2560,
  readout: 3072,
  feedback: 512,
  status_note: 256,
  metadata: 2048,
} as const;

// Domain checks embedded in the page; the guide requires the same checks before external writes.
export const AB_TESTER_SHUTDOWN_SCOPE_HELPERS = `
  function shutdownScopeIssue(value, requested, observed) {
    const flag = (value.approved_plan || value.plan || {}).flag || {};
    if (!flag.key || !flag.targeting) return "No approved experiment flag and population are available.";
    if (requested.flag_key !== flag.key || requested.population !== flag.targeting) return "Refused: the requested flag or population differs from the experiment's approved scope. Ask the space session to inspect live targeting and raise a scope-resolution question.";
    if (observed && ((observed.flag_key && observed.flag_key !== flag.key) || (observed.population && observed.population !== flag.targeting))) return "Refused: the observed flag or population differs from the experiment's approved scope. Ask the space session to inspect live targeting and raise a scope-resolution question before trying again.";
    return "";
  }
`;
// Kit candidate: validate per-field byte reserves and the remaining metadata budget.
export const AB_TESTER_RECORD_BUDGET_HELPERS = `
  const MAX_CADENCE_HOURS = ${AB_TESTER_MAX_CADENCE_HOURS};
  const CHILD_RECORD_BUDGETS = ${JSON.stringify(AB_TESTER_CHILD_RECORD_BUDGETS)};
  function childRecordBudgetIssue(name, value) {
    const budget = name === "series" ? CHILD_RECORD_BUDGETS.series : name === "tasks" ? (value.response ? CHILD_RECORD_BUDGETS.tasks : CHILD_RECORD_BUDGETS.task_before_response) : null;
    if (budget === null || jsonBytes(value) <= budget) return "";
    return name === "series" ? "Series exceeds its byte budget. Shorten labels/notes or thin older points, keeping the newest observation." : "Task exceeds its byte budget. Shorten old result/detail text; question changes require a fresh asked_at and approval.";
  }
  function planCadenceIssue(plan) {
    const hours = plan && plan.cadence_hours !== undefined ? plan.cadence_hours : 24;
    return typeof hours !== "number" || !isFinite(hours) || hours < 1 || hours > MAX_CADENCE_HOURS ? "The cadence must be between 1 and " + MAX_CADENCE_HOURS + " hours. Revise the plan before scheduling it." : "";
  }
  function recordBudgetIssue(value) {
    const cadenceIssue = planCadenceIssue(value.plan); if (cadenceIssue) return cadenceIssue;
    for (const key of ["plan", "approved_plan"]) if (value[key] !== undefined && jsonBytes(value[key]) > PLAN_BUDGET) return "The " + key + " exceeds the 7 KiB plan budget. Use Revise to shorten it.";
    for (const [key, budget] of Object.entries(RECORD_RESERVES)) if (key !== "metadata" && value[key] !== undefined && jsonBytes(value[key]) > budget) return "The " + key + " exceeds its record reserve. Ask the space session to shorten it.";
    const metadata = Object.fromEntries(Object.entries(value).filter(([key]) => !["plan", "approved_plan"].includes(key) && !(key in RECORD_RESERVES)));
    if (jsonBytes(metadata) > RECORD_RESERVES.metadata) return "A/B test metadata exceeds its record reserve. Ask the space session to shorten the title and observation notes or remove redundant observed labels, preserving approved scope and owner IDs, then retry.";
    if (jsonBytes(value) > RECORD_BUDGET) return "The experiment exceeds its record budget.";
    return "";
  }
`;

export const AB_TESTER_EXPERIMENTS_COLLECTION = "experiments";
export const AB_TESTER_SUGGESTIONS_COLLECTION = "suggestions";
export const AB_TESTER_TASKS_COLLECTION = "tasks";
export const AB_TESTER_SERIES_COLLECTION = "series";
export const AB_TESTER_STEPS_COLLECTION = "steps";

const id = (max: number) => ({ type: "string", minLength: 1, maxLength: max });
const text = (max: number) => ({ type: "string", maxLength: max });
const time = text(40);
const oneOf = (...values: string[]) => ({ type: "string", enum: values });
const number = { type: "number" };
const count = { type: "integer", minimum: 0 };
const list = (items: Record<string, unknown>, max: number) => ({
  type: "array",
  maxItems: max,
  items,
});
const evidence = list(
  {
    type: "object",
    required: ["title"],
    properties: { session_id: text(100), title: text(100), note: text(250) },
  },
  3,
);
const metric = {
  type: "object",
  additionalProperties: false,
  required: ["name", "unit", "direction", "mde", "how_measured"],
  properties: {
    name: id(100),
    unit: text(24),
    direction: oneOf("lower", "higher"),
    mde: { type: "number", exclusiveMinimum: 0, maximum: 1e18 },
    how_measured: id(500),
  },
};
export const AB_TESTER_PLAN_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: [
    "revision",
    "summary",
    "hypothesis",
    "flag",
    "variants",
    "success_metric",
    "guardrails",
    "ramp",
    "decision_rule",
    "duration_days",
  ],
  properties: {
    revision: { type: "integer", minimum: 1, maximum: 1000000 },
    summary: id(300),
    hypothesis: id(400),
    flag: {
      type: "object",
      additionalProperties: false,
      required: ["key", "targeting"],
      properties: { key: id(100), targeting: id(240), code: text(300) },
    },
    variants: {
      type: "object",
      additionalProperties: false,
      required: ["control", "treatment"],
      properties: { control: id(100), treatment: id(100) },
    },
    success_metric: metric,
    guardrails: {
      type: "array",
      minItems: 1,
      maxItems: 5,
      items: {
        type: "object",
        additionalProperties: false,
        required: ["name", "unit", "threshold", "breach_when", "how_measured"],
        properties: {
          name: id(100),
          unit: text(24),
          threshold: { type: "number", minimum: -1e18, maximum: 1e18 },
          breach_when: oneOf("above", "below"),
          how_measured: id(300),
        },
      },
    },
    ramp: {
      type: "array",
      minItems: 1,
      maxItems: 8,
      items: {
        type: "object",
        additionalProperties: false,
        required: ["percentage", "min_hours", "min_sample_per_variant"],
        properties: {
          percentage: { type: "number", exclusiveMinimum: 0, maximum: 50 },
          min_hours: { type: "number", exclusiveMinimum: 0, maximum: 1000000 },
          min_sample_per_variant: { type: "integer", minimum: 1, maximum: 1e12 },
        },
      },
    },
    decision_rule: id(500),
    duration_days: { type: "number", exclusiveMinimum: 0, maximum: 1000000 },
    cadence_hours: {
      type: "number",
      minimum: 1,
      maximum: AB_TESTER_MAX_CADENCE_HOURS,
      default: 24,
    },
    guardrail_action: {
      type: "string",
      enum: ["ask_first", "stop_automatically"],
      default: "ask_first",
    },
    markdown: text(200),
  },
};

export const AB_TESTER_EXPERIMENT_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["title", "stage"],
  properties: {
    title: id(160),
    description: text(2046),
    source: oneOf("suggested", "user"),
    evidence,
    stage: oneOf("new", "evaluating", "planned", "not_feasible", "running", "paused", "done"),
    feasibility: {
      type: "object",
      additionalProperties: false,
      required: ["verdict", "checks"],
      properties: {
        verdict: oneOf("feasible", "caveats", "not_feasible"),
        checks: list(
          {
            type: "object",
            required: ["label", "status"],
            properties: { label: id(100), status: oneOf("pass", "warn", "fail"), note: text(300) },
          },
          4,
        ),
        sample_estimate: text(200),
        unblockers: list(text(100), 3),
      },
    },
    plan: AB_TESTER_PLAN_SCHEMA,
    approved_plan: AB_TESTER_PLAN_SCHEMA,
    approved_at: text(30),
    feedback: list(
      {
        type: "object",
        required: ["text"],
        properties: {
          text: text(100),
          at: text(30),
          by: text(40),
          kind: oneOf("feedback", "go", "context", "agent"),
        },
      },
      2,
    ),
    current_step: { type: "integer", minimum: 0, maximum: 7 },
    flag_state: {
      type: "object",
      properties: {
        flag_key: text(100),
        population: text(240),
        percentage: { type: "number", minimum: 0, maximum: 100 },
        variant: text(100),
        observed_at: text(30),
        note: text(100),
      },
    },
    guardrail_status: oneOf("unknown", "ok", "breached", "stopped", "awaiting_approval"),
    readout: {
      type: "object",
      properties: {
        effect: { type: "number", minimum: -1e18, maximum: 1e18 },
        lower: { type: "number", minimum: -1e18, maximum: 1e18 },
        upper: { type: "number", minimum: -1e18, maximum: 1e18 },
        confidence: text(100),
        summary: text(1600),
        guardrails: text(800),
        recommendation: oneOf("ship", "kill", "inconclusive"),
        at: text(30),
      },
    },
    owner_session_id: text(100),
    owner_space_id: text(100),
    loop_session_id: text(100),
    check_timer_id: id(100),
    stall_timer_id: id(100),
    last_check_at: text(30),
    next_check_at: text(30),
    status_note: text(250),
    updated_at: text(30),
  },
};
export const AB_TESTER_SUGGESTION_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["title", "status"],
  properties: {
    title: id(200),
    description: text(2000),
    evidence,
    status: oneOf("open", "picked", "dismissed", "not_feasible", "saved"),
    updated_at: time,
  },
};
export const AB_TESTER_TASK_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["experiment_id", "title", "status"],
  properties: {
    experiment_id: id(100),
    title: id(300),
    detail: text(4000),
    kind: oneOf("ramp", "guardrail_stop", "ship", "kill", "deploy", "analysis", "other"),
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
    plan_revision: { type: "integer", minimum: 1 },
    step: { type: "integer", minimum: 0, maximum: 7 },
    flag_key: text(200),
    population: text(600),
    owner_session_id: text(100),
    from_percentage: { type: "number", minimum: 0, maximum: 100 },
    to_percentage: { type: "number", minimum: 0, maximum: 100 },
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
export const AB_TESTER_SERIES_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["experiment_id", "name", "role", "points"],
  properties: {
    experiment_id: id(100),
    name: id(200),
    unit: text(40),
    direction: oneOf("lower", "higher"),
    role: oneOf("primary", "guardrail"),
    threshold: number,
    breach_when: oneOf("above", "below"),
    points: list(
      {
        type: "object",
        additionalProperties: false,
        required: ["at", "control", "treatment", "control_n", "treatment_n", "step"],
        properties: {
          at: time,
          control: number,
          treatment: number,
          control_n: count,
          treatment_n: count,
          step: { type: "integer", minimum: 0, maximum: 7 },
          label: text(200),
          note: text(300),
        },
      },
      120,
    ),
    updated_at: time,
  },
};
export const AB_TESTER_STEP_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["experiment_id", "step", "percentage", "status"],
  properties: {
    experiment_id: id(100),
    step: { type: "integer", minimum: 0, maximum: 7 },
    percentage: { type: "number", minimum: 0, maximum: 100 },
    status: oneOf("waiting", "running", "complete", "stopped"),
    plan_revision: { type: "integer", minimum: 1 },
    started_at: time,
    ended_at: time,
    control_n: count,
    treatment_n: count,
    task_id: text(100),
    note: text(1000),
    updated_at: time,
  },
};

const PAGE_STYLE = `
/* Experiment ledger: plan and safety first, paired variant trends below. */
:root {
  --font-body: system-ui, -apple-system, "Segoe UI", sans-serif; --font-data: ui-monospace, monospace;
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
@media (prefers-color-scheme: dark) {
:root:not([data-theme="light"]) {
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
}
.grid2 > *, .kv > *, .row > * { min-width: 0; }
.card { overflow-wrap: anywhere; }
.topbar { padding-left: max(16px, env(safe-area-inset-left, 0px)); padding-right: max(16px, env(safe-area-inset-right, 0px)); }
body::before { content: ""; position: fixed; inset: 0 0 auto; height: env(safe-area-inset-top, 0px); z-index: 10; background: var(--surface); }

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
.topbar { position: sticky; top: env(safe-area-inset-top, 0px); flex-wrap: wrap; z-index: 5; display: flex; align-items: center; gap: 12px; padding: 10px 18px; background: var(--surface); border-bottom: 1px solid var(--border); }
.topbar .spacer { flex: 1; }
.crumb { color: var(--text-2); font-size: 13px; max-width: 48ch; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.conn { font-size: 12px; color: var(--muted); }
main { padding-block: 16px 40px; padding-left: max(16px, env(safe-area-inset-left, 0px)); padding-right: max(16px, env(safe-area-inset-right, 0px)); max-width: 1180px; margin: 0 auto; }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; margin-bottom: 14px; }
.card.attn { border-color: var(--warn); box-shadow: inset 4px 0 0 var(--warn); background: var(--warn-bg); }
.card.attn-soft { border-color: var(--warn); box-shadow: inset 4px 0 0 var(--warn); }
.grid2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr)); gap: 14px; align-items: start; }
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
.sugg-list { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 300px), 1fr)); gap: 12px; }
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
  <h1 class="row" style="gap:6px"><svg width="20" height="20" viewBox="0 0 20 20" aria-hidden="true"><path d="M7 2 H13 M8 2 V8 L3 17 Q3 18 5 18 H15 Q17 18 17 17 L12 8 V2 M6 12 H14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg>A/B tester</h1>
  <span id="crumb" class="crumb"></span>
  <span class="spacer"></span>
  <span id="needs-top"></span>
  <span id="conn" class="conn" role="status"></span>
</div>
<main id="main"><p class="muted">Connecting…</p></main>`;

const PAGE_SCRIPT = `
(async () => {
  "use strict";
  const PLAN_BUDGET = ${AB_TESTER_PLAN_BUDGET};
  const RECORD_RESERVES = ${JSON.stringify(AB_TESTER_RECORD_RESERVES)};
  ${AB_TESTER_SHUTDOWN_SCOPE_HELPERS}
  ${AB_TESTER_RECORD_BUDGET_HELPERS}
  const OPEN = ["pending", "queued", "running", "needs_input"];
  const NEEDS = ["needs_approval", "needs_input", "blocked"];
  const COLLS = ["experiments", "suggestions", "tasks", "series", "steps"];
  // Leave bridge-budget headroom; nominal walk offsets do not prevent startup/recreation bursts.
  const POLL_INTERVAL_MS = { experiments: 3000, tasks: 5000, steps: 5000, series: 15000, suggestions: 15000 };
  const WALK_EVERY_MS = 60000;
  const WALK_STAGGER_MS = 3000;
  // The host limits serialized action params to 8 KiB; leave 128 bytes of headroom.
  const ACTION_PARAMS_BUDGET = 8192 - 128;
  const ACTION_TEXT_FIELDS = { scan_sessions: ["hint", 500], evaluate_experiment: ["context", 4000], revise_plan: ["feedback", 4000], start_experiment: ["note", 4000], respond_to_task: ["text", 4000] };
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
    if ((ui.demo || ui.preview || (typeof client !== "undefined" && client && !client.can(a["data-omnigent-requires"]))) && a["data-omnigent-requires"]) { node.disabled = true; node.title = ui.demo || ui.preview ? "Off in the example" : "Read-only access"; }
    if (tag === "button" && typeof a.id === "string" && a.id.startsWith("approve-") && a.id !== "approve-plan") {
      const task = live.tasks.get(a.id.slice(8));
      if (task && raisesExposure(task.value) && (shutdownPending() || unansweredGuardrailBreach())) { node.disabled = true; node.title = "A turn-off or unanswered guardrail breach is pending; exposure-increasing approvals are suspended."; }
    }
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
  function inlineMd(text, cls) {
    const span = document.createElement("div");
    span.className = cls || "desc";
    span.innerHTML = mdInline(String(text || "").replace(/\\s+/g, " ")); // mdInline escapes first
    return span;
  }
  const byCreated = (a, b) => (a.createdAt || "").localeCompare(b.createdAt || "");

  // Clearly synthetic example; held only in memory, including in gallery previews.
  const demoAt = (i) => new Date(Date.now() - (5 - i) * 86400000).toISOString();
  const DEMO_PLAN = {
    revision: 1, summary: "Test whether compact search results increase successful searches.",
    hypothesis: "Compact results reduce scanning effort and increase successful searches.",
    flag: { key: "compact_results_example", targeting: "Random eligible visitors", code: "Search results component" },
    variants: { control: "Current result cards", treatment: "Compact result cards" },
    success_metric: { name: "Successful searches", unit: "%", direction: "higher", mde: 1, how_measured: "Successful searches divided by eligible searches, per assigned variant." },
    guardrails: [{ name: "Error rate", unit: "%", threshold: 0.5, breach_when: "above", how_measured: "Errors divided by requests, per variant." }],
    ramp: [1, 5, 25, 50].map((percentage) => ({ percentage, min_hours: 24, min_sample_per_variant: 10000 })),
    decision_rule: "After the final planned window, recommend ship only if the effect interval excludes zero, clears the MDE and all guardrails pass. Otherwise report inconclusive or kill.",
    duration_days: 14, cadence_hours: 24, guardrail_action: "ask_first",
  };
  const DEMO = {
    experiments: [{ id: "x", value: { title: "Compact search results", source: "suggested", stage: "running", plan: DEMO_PLAN, approved_plan: DEMO_PLAN,
      current_step: 1, flag_state: { percentage: 5, observed_at: demoAt(5) }, guardrail_status: "ok", last_check_at: demoAt(5),
      status_note: "The 5% step is complete. Waiting for your approval to ramp to 25%.",
      feasibility: { verdict: "feasible", checks: [{ label: "Flag targeting", status: "pass", note: "Percentage targeting is available." }, { label: "Per-variant metrics", status: "pass", note: "Success and errors are readable for both variants." }], sample_estimate: "Made-up estimate: 20,000 searches per day per variant at 5%." },
      feedback: [{ kind: "go", text: "Go with ask_first. Ask me before any flag change.", at: demoAt(0) }], updated_at: demoAt(5) } }],
    tasks: [{ id: "ramp", value: { experiment_id: "x", title: "Ramp compact results to 25%", kind: "ramp", status: "needs_approval", asked_at: demoAt(5), ask: "Change compact_results_example from 5% to 25% for eligible visitors? Minimum 24 hours and 10,000 samples per variant.", plan_revision: 1, step: 2, from_percentage: 5, to_percentage: 25 } }],
    steps: [{ id: "step0", value: { experiment_id: "x", step: 0, percentage: 1, status: "complete", note: "24 hours and sample target met." } }, { id: "step1", value: { experiment_id: "x", step: 1, percentage: 5, status: "complete", note: "All guardrails passed; next ramp awaits approval." } }],
    series: [
      { id: "success", value: { experiment_id: "x", name: "Successful searches", unit: "%", direction: "higher", role: "primary", points: [0,1,2,3,4,5].map((i) => ({ at: demoAt(i), control: 65 + i * 0.1, treatment: 65.4 + i * 0.3, control_n: 12000 + i * 5000, treatment_n: 12000 + i * 5000, step: i < 2 ? 0 : 1 })) } },
      { id: "errors", value: { experiment_id: "x", name: "Error rate", unit: "%", role: "guardrail", threshold: 0.5, breach_when: "above", points: [0,1,2,3,4,5].map((i) => ({ at: demoAt(i), control: 0.2, treatment: 0.21 + i * 0.01, control_n: 12000 + i * 5000, treatment_n: 12000 + i * 5000, step: i < 2 ? 0 : 1 })) } },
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
  const ownShutdownAnswers = new Map(); // local action id -> shutdown task id
  let goSubmission = null;
  const actions = new Map();
  const tracked = [];
  const recent = [];

  let renderQueued = false;
  function scheduleRender() {
    if (renderQueued) return;
    renderQueued = true;
    setTimeout(() => { renderQueued = false; render(); }, 16);
  }

  function setLocal(name, doc) { markFresh(fresh, name, doc.id, doc); live[name].set(doc.id, doc); if (name === "experiments") invalidatePreStartRetries(live.experiments); scheduleRender(); }
  function setDeleted(name, id) { markFresh(fresh, name, id, null); live[name].delete(id); if (name === "experiments") { retireObservedTarget(id); invalidatePreStartRetries(live.experiments); } scheduleRender(); }

  function applySnapshot(name, items, complete) {
    const map = mergeSnapshot(pagination.mergeKnown, live[name], items, complete, fresh, name, Date.now());
    if (name === "experiments") { for (const id of map.keys()) retireObservedTarget(id); invalidatePreStartRetries(map); }
    if (name === "tasks") {
      for (const [id, sent] of sentAnswers) {
        const d = map.get(id);
        if (!d || d.value.response || !NEEDS.includes(d.value.status)) sentAnswers.delete(id);
        else if (taskQuestion(d.value) !== sent.question) questionChanged(id, sent.question);
      }
      for (const [key, pending] of unresolvedAnswers) {
        if (!pending || !pending.taskId) continue;
        const d = map.get(pending.taskId);
        const awaitingShutdownReceipt = d && ["guardrail_stop", "kill"].includes(d.value.kind) && d.value.status === "needs_approval" && taskQuestion(d.value) === pending.question;
        if (awaitingShutdownReceipt) continue;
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

  // Kit candidate: a receipt callback shared by initial action requests and Retry.
  function requestAction(name, params, options) {
    const task = name === "respond_to_task" && live.tasks.get(params.task_id);
    const shutdown = task && ["guardrail_stop", "kill"].includes(task.value.kind);
    return client.agent.request(name, params, options).then((receipt) => {
      if (shutdown) ownShutdownAnswers.set(receipt.actionId, task.id);
      return receipt;
    });
  }
  const { act, openAction, lastTracked, reconcileUnresolved, track, mergeActions } = createActionTools({
    client: { agent: { request: requestAction, watch: (...args) => client.agent.watch(...args) } }, actions, tracked, recent, busy, unresolved, unresolvedByKey: unresolvedAnswers, unresolvedTargets, unresolvedRequests, errs, scheduleRender,
    isDisabled: () => ui.demo || ui.preview || !canAct(), hideProgress: () => ui.demo, isProtected: (key) => ["eval", "rev", "go"].includes(key), blockedKey: "reset", openStatuses: OPEN,
    isKeyProtected: (key, name) => name === "respond_to_task" || key === "ctl" || key === "off", retryBlockedReason: preStartRetryBlock,
    retryUnknownMessage: "Retry to check its outcome before discarding the target.", retryKeyUnknownMessage: "Retry to check its outcome before answering this task again.",
    recoveredMessage: "The earlier request finished. Review the current plan before continuing.", bindingChangedMessage: "The target or plan changed. Review it before continuing.",
    currentTarget: theExperiment, bindingFor: preStartBinding, sameBinding: samePreStartBinding,
    sameTarget: (binding) => { const c = theExperiment(); return !!c && c.id === binding.targetId && (c.createdAt || null) === binding.createdAt; },
    invalidateRetries: () => invalidatePreStartRetries(live.experiments),
    taskQuestion, getTask: (id) => live.tasks.get(id), questionChanged, answerLock, randomId,
    textFields: ACTION_TEXT_FIELDS, paramsBudget: ACTION_PARAMS_BUDGET,
  });

  function preStartBinding(key, c) {
    return recordBinding(c, c && c.value.plan ? c.value.plan.revision ?? null : 0);
  }
  function samePreStartBinding(key, binding, c) {
    return sameRecordBinding(binding, c, c && c.value.plan ? c.value.plan.revision ?? null : 0);
  }
  function boundParams(c, key, allowNoPlan) {
    const revision = c.value.plan ? c.value.plan.revision : 0;
    if (!Number.isInteger(revision) || revision < (c.value.plan || !allowNoPlan ? 1 : 0)) {
      errs.set(key, { message: "The plan has no valid revision. Ask the space session to repair it before continuing." });
      scheduleRender(); return null;
    }
    return { experiment_id: c.id, plan_revision: revision };
  }
  function invalidatePreStartRetries(experiments) {
    const current = newestExperiment(experiments);
    for (const key of ["eval", "rev", "go"]) {
      const error = errs.get(key);
      if (key === "go" && unresolved.has(key)) continue;
      if (!error || !error.binding || samePreStartBinding(key, error.binding, current)) continue;
      if (unresolved.has(key)) errs.set(key, { message: "An earlier request belonged to a different target or plan; check its status.", binding: error.binding });
      else errs.delete(key);
    }
  }
  function currentGoIssue(binding, reconciling) {
    if (ui.demo || ui.preview || !canAct()) return "Edit access is required to approve this plan.";
    const current = theExperiment();
    if (binding && !samePreStartBinding("go", binding, current)) return "This request belongs to a different target or plan.";
    if (!reconciling && unresolved.has("go")) return "Reconcile the original Go request before approving again.";
    if (busy.has("go")) return "A plan approval request is still being sent.";
    if (!current || current.value.stage !== "planned") return "The experiment has moved past this step.";
    if ((drafts["fb-plan"] || "").trim()) return "Send this with Revise, or clear it to approve this revision";
    if (shutdownPending()) return "A turn-off is pending. Wait for its outcome before approving the plan.";
    if (unansweredGuardrailBreach() || ["awaiting_approval", "breached"].includes(current.value.guardrail_status)) return "Resolve the guardrail breach before approving the plan.";
    if (controlPending()) return "A control request is still unresolved. Retry it first.";
    const work = workingAction();
    if (busy.has("rev") || work && !(reconciling && work[0].action === "start_experiment")) return "Another pre-start action is still running.";
    const plan = current.value.plan;
    if (!plan || !Number.isInteger(plan.revision) || plan.revision < 1) return "The plan has no valid revision. Ask the space session to repair it before continuing.";
    return recordBudgetIssue(current.value);
  }
  async function reconcileOriginalGo() {
    const request = unresolvedRequests.get("go"), operationId = unresolved.get("go");
    if (!request || busy.has("go-recovery")) return;
    const prior = errs.get("go") || {};
    const matches = (item) => item.action === request.name && item.params && item.params.request_id === request.requestId;
    const known = [...actions.values()].find(matches);
    busy.add("go-recovery"); scheduleRender();
    try {
      const snapshot = await client.agent.progress(known ? [known.id] : undefined);
      if (unresolvedRequests.get("go") !== request) return;
      let match = (snapshot.items || []).find(matches) || known;
      mergeActions(snapshot.items || []);
      if (!match) {
        const issue = currentGoIssue(request.binding, true);
        if (issue || !operationId) {
          const next = (drafts["fb-plan"] || "").trim() ? " Clear the feedback to retry, or reload after checking the original request." : " Resolve this condition to retry, or reload after checking the original request.";
          errs.set("go", { ...prior, message: (issue || "The original operation key is unavailable.") + next + " No new approval was sent." });
          return;
        }
        const params = JSON.parse(request.params);
        const receipt = await requestAction(request.name, params, { idempotencyKey: operationId });
        if (unresolvedRequests.get("go") !== request) return;
        match = { id: receipt.actionId, action: request.name, params, status: "pending" };
      }
      mergeActions([match]);
      track(match.id); mergeActions(snapshot.items || []);
      unresolved.delete("go"); unresolvedTargets.delete("go"); unresolvedRequests.delete("go");
      errs.set("go", { message: "Recovered the original Go request. This is not a new approval; review its progress before continuing." });
    } catch (error) {
      if (unresolvedRequests.get("go") === request) errs.set("go", { ...prior, message: "Could not recover the original Go request: " + msg(error) + ". Its operation identity is unchanged; Retry will reconcile it again." });
    } finally { busy.delete("go-recovery"); scheduleRender(); }
  }
  function preStartRetryBlock(key, binding) {
    const c = theExperiment();
    const original = binding || (errs.get(key) && errs.get(key).binding);
    if (key === "go" && unresolved.has(key)) return busy.has("go-recovery") ? "Checking the original request…" : "";
    if (key === "go") { const issue = currentGoIssue(original); if (issue) return issue; }
    if (original && !samePreStartBinding(key, original, c)) return "This request belongs to a different target or plan.";
    if (c && unresolvedTargets.has(key) && unresolvedTargets.get(key) !== c.id) return "This request belongs to a different target.";
    const allowed = key === "eval" ? ["new", "not_feasible"] : key === "rev" ? ["planned", "running", "paused"] : ["planned"];
    const evaluationRecovery = key === "eval" && unresolved.has(key) && c && c.value.stage === "planned";
    if (controlPending()) return "A control request is still unresolved. Retry it first.";
    if (!c || (!allowed.includes(c.value.stage) && !evaluationRecovery)) return "The experiment has moved past this step.";
    const names = { eval: "evaluate_experiment", rev: "revise_plan", go: "start_experiment" };
    if (["eval", "rev", "go"].some((other) => other !== key && busy.has(other))) return "Another pre-start request is still being sent.";
    if ([...actions.values()].some((a) => OPEN.includes(a.status) && Object.values(names).includes(a.action) && !(unresolved.has(key) && a.action === names[key]))) return "Another pre-start action is still running.";
    return "";
  }
  async function run(key, fn, prefix, lock, question) {
    lock = lock || key;
    if (ui.demo || ui.preview || !client.can("write") || busy.has(lock)) return false;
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
      if (name === "experiments") options.id = pending.id;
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
        const issue = name === "experiments" ? recordBudgetIssue(value) : childRecordBudgetIssue(name, value); if (issue) throw new Error(issue);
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
    node.addEventListener("input", () => { drafts[draftKey] = node.value; if (id === "fb-plan") syncGoFeedback(node.value); });
    node.addEventListener("compositionstart", () => { ui.composing = node; });
    node.addEventListener("compositionend", () => { if (ui.composing === node) { ui.composing = null; scheduleRender(); } });
    if (onEnter) node.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (tag === "input" || e.metaKey || e.ctrlKey)) { e.preventDefault(); onEnter(); }
    });
    return node;
  }
  function syncGoFeedback(value) {
    const go = document.getElementById("approve-plan"), hint = document.getElementById("plan-feedback-hint");
    if (go) go.disabled = ui.demo || ui.preview || !canAct() || !!String(value || "").trim() || go.dataset.blocked === "true";
    if (hint) hint.hidden = !String(value || "").trim();
    const retry = document.querySelector('[data-retry-key="go"]');
    if (retry) retry.disabled = !!preStartRetryBlock("go");
  }
  function errLine(key) {
    const e = errs.get(key);
    if (!e) return null;
    const blocked = e.retry && ["eval", "rev", "go"].includes(key) ? preStartRetryBlock(key) : "";
    const receiptRecovery = key === "go" && unresolved.has(key);
    const retry = () => {
      if (key === "go" && (receiptRecovery || unresolved.has(key))) { if (goSubmission) goSubmission.retried = true; return reconcileOriginalGo(); }
      if (["eval", "rev", "go"].includes(key) && preStartRetryBlock(key)) { scheduleRender(); return; }
      if (key === "go" && goSubmission) goSubmission.retried = true;
      return e.retry();
    };
    return h("p", { class: "error", role: "alert" }, e.message + " ",
      e.retry ? h("button", { type: "button", class: "link", "data-retry-key": key, "data-omnigent-requires": key === "go" ? "action" : null, disabled: !!blocked, onclick: retry }, "Retry") : null,
      blocked ? " " + blocked : null);
  }
  function badge(text, tone) {
    return h("span", { class: "badge " + (tone || "") }, h("span", { class: "dot" }), text);
  }
  const STAGE = {
    new: ["Target picked", "accent"], evaluating: ["Evaluating", "accent"],
    planned: ["Plan ready", "warn"], not_feasible: ["Not workable", "crit"], running: ["Running", "good"],
    paused: ["Paused", "serious"], done: ["Done", ""],
  };
  const stageBadge = (stage) => badge((STAGE[stage] || [stage])[0], (STAGE[stage] || [])[1]);
  const TASK = {
    todo: ["To do", ""], running: ["Running", "accent"], needs_approval: ["Needs approval", "warn"],
    needs_input: ["Needs input", "warn"], blocked: ["Blocked", "serious"], done: ["Done", "good"],
    failed: ["Failed", "crit"], skipped: ["Skipped", ""],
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
  function newestExperiment(experiments) {
    let pick = null;
    for (const c of experiments.values()) if (!pick || (c.createdAt || "") > (pick.createdAt || "")) pick = c;
    return pick;
  }
  function theExperiment() { return newestExperiment(store.experiments); }
  const mine = (coll, c) => [...store[coll].values()].filter((d) => c && d.value.experiment_id === c.id);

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
  const { needsPanel, tasksCard } = createTaskCards({ h, ui, busy, drafts, field, respondTask,
    refAttrs: (task, title) => refAttrs("tasks", task, title), badge, TASK, NEEDS, md, errLine,
    getTasks: (c) => mine("tasks", c), getRelated: () => null,
    sentAnswers, waiting, rel, openSessionBtn, detailsBox, questionOf: (task) => taskQuestion(task.value), lockFor: answerLock, answerOf,
    isAnswerLocked: (key, question) => { const pending = unresolvedAnswers.get(key); return !!(pending && pending.question === question); },
  });
  function controlPending() { return busy.has("ctl") || unresolvedAnswers.has("ctl") || !!openAction("control_experiment"); }
  function workingAction() {
    const ctl = openAction("control_experiment"); if (ctl) return [ctl, "Updating the experiment…"];
    const e = openAction("evaluate_experiment"); if (e) return [e, "Checking flag access, per-variant metrics and sample size, then drafting a plan…"];
    const r = openAction("revise_plan"); if (r) return [r, "Revising the plan with your feedback…"];
    const s = openAction("start_experiment"); if (s) return [s, "Preparing the first ramp approval…"];
    return null;
  }
  const planWaiting = (c) => !!c && c.value.stage === "planned" && !workingAction() && !busy.has("go") && !busy.has("rev") && unresolved.size === 0;
  function seriesStats(s, variant) {
    const v = s.value;
    const pts = (v.points || []).slice(-120).filter((p) => isNum(p[variant])).map((p) => Object.assign({}, p, { value: p[variant] }));
    return { series: s, variant, dir: v.direction || "lower", unit: v.unit, pts, threshold: v.threshold,
      latest: pts.length ? pts[pts.length - 1].value : null, name: v.name, guardrail: v.role === "guardrail" };
  }
  // ---------- chrome ----------
  function renderConn() {
    const states = COLLS.map((n) => conn[n]);
    const status = document.getElementById("conn");
    if (!status) return;
    status.textContent = states.includes("reconnecting") ? "Reconnecting…" : states.includes("stale") ? "Offline, showing last data" : states.includes("loading") ? "Loading…" : "";
  }
  function renderTop() {
    const c = theExperiment();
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
  const demoBanner = () => h("div", { class: "notice demo", role: "note" }, h("span", {}, h("strong", {}, "Example A/B test. "), "Made-up data showing what a running A/B test looks like. Buttons are off here."),
    h("button", { type: "button", class: "small", onclick: () => setDemo(false) }, "Back to picking a change"));

  function render() {
    if (ui.composing && document.contains(ui.composing)) return;
    ui.composing = null;
    const active = document.activeElement;
    const focus = active && active.id ? { id: active.id, s: active.selectionStart, e: active.selectionEnd } : null;
    const main = document.getElementById("main");
    if (!main) return;
    const scrollY = window.scrollY || 0;
    let content;
    if (!ui.demo && !loaded.__first) content = [h("p", { class: "muted" }, h("span", { class: "spinner" }), " Loading…")];
    else {
      const c = theExperiment();
      content = [ui.demo ? demoBanner() : null, c ? renderExperiment(c) : renderPick()];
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
    const map = { new: 1, evaluating: 1, not_feasible: 1, planned: 2, running: 3, paused: 3, done: 3 };
    const idx = stage ? (map[stage] === undefined ? 1 : map[stage]) : 0;
    const names = ["Target", "Feasibility", "Plan", "A/B test"];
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
        h("h2", {}, "What change should we test?"),
        h("p", { class: "sub" }, "One production A/B test per space. Pick a change, check flag and metric access, review the plan and say Go. Every ramp waits for approval.")),
      stepper(null),
      h("section", { class: "grid2" }, scanCard(), ownCard()),
      errLine("reset"), suggestionsSection(),
      h("p", { class: "muted small-text", style: "margin-top:20px" }, "Want to see a running A/B test? ",
        h("button", { type: "button", class: "link small-text", onclick: () => setDemo(true) }, "See an example A/B test")),
    ];
  }
  function scanCard() {
    const open = openAction("scan_sessions");
    const last = lastTracked("scan_sessions");
    const hint = () => (drafts["scan-hint"] || "").trim();
    const go = () => act("scan", "scan_sessions", hint() ? { hint: hint() } : {});
    return h("div", { class: "card stack" },
      h("h3", {}, "Suggest from my recent sessions"),
      h("p", { class: "sub small-text" }, "Find changes ready for a production check, such as a benchmark win that can ship behind a feature flag."),
      h("p", { class: "muted small-text" }, "People with access to this space can see the suggestions and the session details they cite."),
      field("scan-hint", { placeholder: "Optional focus, e.g. “search ranking change”", maxlength: 500, "data-omnigent-requires": "action", onEnter: go }),
      h("div", { class: "row" }, h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: !!open || busy.has("scan"), onclick: go },
        open ? "Scanning…" : busy.has("scan") ? "Requesting…" : store.suggestions.size ? "Scan again" : "Scan recent sessions")),
      errLine("scan"),
      actionStatus(open || last, { open: "Reading your recent sessions…" }));
  }
  function ownCard() {
    return h("div", { class: "card stack" },
      h("h3", {}, "…or name the target yourself"),
      h("p", { class: "sub small-text" }, "Name the hypothesis and the code or feature flag behind it. The initial check is read-only."),
      field("own-title", { placeholder: "e.g. Faster search ranking increases successful searches", maxlength: 160, "data-omnigent-requires": "write", onEnter: () => pick(null) }),
      field("own-desc", { multiline: true, rows: 3, maxlength: 2046, placeholder: "Context: code or flag, success metric, guardrails and intended population", "data-omnigent-requires": "write" }),
      h("div", { class: "row" }, h("button", { type: "button", class: "primary", "data-omnigent-requires": "write", disabled: busy.has("own") || [...busy].some((k) => k.startsWith("pick:")) || targetCreatePending() || suggestionRecoveryBusy(), onclick: () => pick(null) }, busy.has("own") ? "Starting…" : "Test this change")),
      errLine("own"));
  }
  function fitSuggestionEvidence(source) {
    const evidence = JSON.parse(JSON.stringify(source.slice(0, 3)));
    const budget = RECORD_RESERVES.evidence;
    if (jsonBytes(evidence) <= budget) return evidence;
    for (const field of ["note", "title"]) for (const item of evidence) {
      const original = item[field];
      if (typeof original !== "string" || !original) continue;
      item[field] = "";
      if (jsonBytes(evidence) > budget) continue;
      item[field] = original;
      fitTextToBytes(evidence, item, field, budget, "The source references exceed the evidence reserve. Ask the space session to select fewer references.");
      return evidence;
    }
    throw new Error("The source references exceed the evidence reserve. Ask the space session to select fewer references.");
  }
  function pick(sugg) {
    if (targetCreatePending() || suggestionRecoveryBusy()) return;
    const key = sugg ? "pick:" + sugg.id : "own";
    return run(key, async () => {
      let value = pendingCreates[key] && pendingCreates[key].value;
      if (!value && sugg) {
        const s = sugg.value;
        value = { title: Array.from(s.title).slice(0, 160).join(""), stage: "new", source: "suggested", updated_at: nowIso() };
        if (s.description) {
          const holder = { description: Array.from(s.description).slice(0, 2046).join("") };
          fitTextToBytes(holder, holder, "description", RECORD_RESERVES.description + jsonBytes({ description: "" }) - 2, "The suggestion description could not fit.");
          value.description = holder.description;
        }
        if ((s.evidence || []).length) value.evidence = fitSuggestionEvidence(s.evidence);

      } else if (!value) {
        const title = (drafts["own-title"] || "").trim();
        if (!title) throw new Error("Name the target first.");
        value = { title, stage: "new", source: "user", updated_at: nowIso() };
        const desc = (drafts["own-desc"] || "").trim();
        if (desc) value.description = desc;
      }
      const issue = recordBudgetIssue(value); if (issue) throw new Error(issue);
      if (!pendingCreates[key]) pendingCreates[key] = { value: JSON.parse(JSON.stringify(value)), id: randomId("pick") };
      value = pendingCreates[key].value;
      const doc = await createPending("experiments", key);
      if (!doc) return;
      setLocal("experiments", doc);
      if (!sugg) {
        if ((drafts["own-title"] || "").trim() === value.title) drafts["own-title"] = "";
        if ((drafts["own-desc"] || "").trim() === (value.description || "")) drafts["own-desc"] = "";
      }
      // Request right away: the host accepts an action only shortly after the click.
      if (canAct() && !(await act("eval", "evaluate_experiment", { experiment_id: doc.id, plan_revision: 0 }, undefined, undefined, false, undefined, preStartBinding("eval", doc)))) {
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
  async function hasExperiment() {
    let cursor = null;
    const seen = new Set();
    for (let pages = 0; pages < 10; pages++) {
      const page = await cols.experiments.list(cursor ? { limit: 1, cursor } : { limit: 1 });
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

    const tried = v.status === "not_feasible", picked = v.status === "picked";
    const offerKey = "offer:" + s.id;
    const offerAgain = () => {
      if (targetCreatePending() || suggestionRecoveryBusy() || busy.has("own") || [...busy].some((key) => key.startsWith("pick:"))) return;
      return run(offerKey, async () => {
        if (await hasExperiment()) throw new Error("A target already exists; reopen it before changing this suggestion.");
        if (targetCreatePending() || busy.has("own") || [...busy].some((key) => key.startsWith("pick:"))) throw new Error("Wait for the target request to finish first.");
        await mutate("suggestions", s.id, (x) => { if (x.status !== "picked") return null; x.status = "saved"; x.updated_at = nowIso(); return x; });
      });
    };
    return h("div", Object.assign({ class: "card sugg" + (tried ? " tried" : "") }, refAttrs("suggestions", s, v.title)),
      h("div", { class: "row" }, tried ? badge("Not workable last time", "crit") : picked ? badge("Previously picked", "warn") : v.status === "saved" ? badge("Saved", "accent") : badge("Suggested", "accent")),
      h("div", { class: "t" }, v.title),
      v.description ? inlineMd(v.description) : null,

      (v.evidence || []).slice(0, 3).map((e) => h("div", { class: "row small-text muted", style: "flex-wrap:nowrap" },
        h("span", {}, "↳ " + e.title + (e.note ? ": " + e.note : "")), openSessionBtn(e.session_id, "Open"))),
      h("div", { class: "row actions" },
        picked ? h("button", { type: "button", "data-omnigent-requires": "write", disabled: picking || busy.has("reset") || busy.has(offerKey), onclick: offerAgain }, busy.has(offerKey) ? "Restoring…" : "Offer again") : h("button", { type: "button", class: tried ? "" : "primary", "data-omnigent-requires": "write", disabled: picking || busy.has(dkey), onclick: () => pick(s) }, busy.has(key) ? "Starting…" : tried ? "Try again" : "Test this"),
        picked ? null : h("button", { type: "button", "data-omnigent-requires": "write", disabled: picking || busy.has(dkey), onclick: () => run(dkey, () => mutate("suggestions", s.id, (x) => { if (!["open", "saved", "not_feasible"].includes(x.status)) return null; x.status = "dismissed"; x.updated_at = nowIso(); return x; })) }, busy.has(dkey) ? "Dismissing…" : "Dismiss")),
      errLine(key), errLine(dkey), errLine(offerKey));
  }
  function otherSuggestions() {
    if (ui.demo) return null;
    const rest = [...store.suggestions.values()].filter((s) => ["open", "saved"].includes(s.value.status || "open")).sort(byCreated);
    if (!rest.length) return null;
    return h("div", { style: "margin-top:14px" }, detailsBox("others", "Other suggestions from the scan (" + rest.length + ")", [
      h("p", { class: "sub small-text" }, "This A/B tester works on one target. To test another change, create another A/B tester and enter it there."),
      rest.map((s) => h("div", Object.assign({ class: "item" }, refAttrs("suggestions", s, s.value.title)),
        h("div", { class: "t" }, s.value.title), s.value.description ? inlineMd(s.value.description, "sub small-text") : null)),
    ]));
  }

  // ---------- the experiment ----------
  function renderExperiment(c) {
    const v = c.value;
    const running = ["running", "paused", "done"].includes(v.stage);
    return [
      h("div", refAttrs("experiments", c, v.title),
        h("div", { class: "row" }, stageBadge(v.stage),
          h("span", { class: "muted small-text" }, v.source === "suggested" ? "Suggested from your sessions" : "Your target"),
          v.updated_at ? h("span", { class: "muted small-text" }, "· updated " + rel(v.updated_at)) : null),
        h("h2", { style: "margin-top:6px" }, v.title),
        v.description ? md(v.description, "sub") : null),
      stepper(v.stage),
      running ? renderRunning(c) : renderPre(c),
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
    const body = [h("p", { class: "t" }, f.verdict === "not_feasible" ? "Not workable yet" : f.verdict === "caveats" ? "Workable with caveats" : "Workable"),
      (f.checks || []).map((ck) => h("div", { class: "item" }, badge(ck.status, ck.status === "pass" ? "good" : ck.status === "fail" ? "crit" : "warn"), " " + ck.label, h("p", { class: "sub" }, ck.note || ""))),
      f.sample_estimate ? h("p", { class: "sub" }, "Traffic and sample estimate: " + f.sample_estimate) : null,
      (f.unblockers || []).map((note) => h("p", { class: "sub" }, note))];
    return collapsed ? detailsBox("feas", "Workable check", body) : h("div", { class: "card" }, h("h3", {}, "Workable check"), body);
  }
  function metricCard(v) {
    const m = (v.plan || {}).success_metric || {};
    return m.name ? h("div", { class: "card" }, h("h3", {}, "Success metric"), h("p", {}, m.name + " · " + (m.direction || "lower") + " is better"), h("p", { class: "sub" }, "Minimum detectable effect: " + fmt(m.mde, m.unit)), h("p", {}, m.how_measured || "")) : null;
  }
  function safetyCard(v) {
    const p = v.approved_plan;
    const active = p && !!v.approved_at && v.stage === "running" && v.plan && p.revision === v.plan.revision && !!v.owner_session_id && v.owner_space_id === client.context.app.id;
    const action = active && p.guardrail_action === "stop_automatically" ? "stop_automatically" : "ask_first";
    return h("div", { class: "card" + (action === "stop_automatically" ? " attn-soft" : ""), "data-safety": "approved" },
      h("h3", {}, "If a guardrail breaks: " + (action === "stop_automatically" ? "Stop on its own" : "Ask me first")),
      h("p", { class: "sub" }, p ? "Approved plan revision " + p.revision + (active ? " · active" : " · automatic stop not active") : "No approved plan. No automatic flag changes are authorized."),
      p && !active && p.guardrail_action === "stop_automatically" ? h("p", { class: "sub" }, "Saved setting: Stop on its own. Guardrails are not being checked and automatic stop is off until Go approves the current plan and monitoring resumes.") : null,
      h("p", {}, action === "stop_automatically" ? "On a breach: serve control to the whole approved population immediately, then notify you with a task. Every other flag change still needs an approved task." : "On a breach: pause the experiment and ask you to turn the flag off. The flag stays where it is until you approve."));
  }
  function planBody(v) {
    const p = v.plan || {}, flag = p.flag || {}, variants = p.variants || {}, m = p.success_metric || {};
    const action = p.guardrail_action === "stop_automatically" ? "stop_automatically" : "ask_first";
    return [
      h("p", { class: "t" }, p.summary || "Plan pending"),
      h("p", {}, p.hypothesis || ""),
      h("div", { class: "notice", "data-safety": "draft" }, h("span", {}, "If a guardrail breaks: "), h("strong", {}, action === "stop_automatically" ? "Stop on its own. " : "Ask me first (default). "), action === "stop_automatically" ? "The agent turns the flag off at once, then tells you. Every ramp and final ship or kill still waits for approval." : "The agent pauses and asks before turning the flag off."),
      h("dl", { class: "kv" }, h("dt", {}, "Flag"), h("dd", {}, flag.key || "Not set"), h("dt", {}, "Population"), h("dd", {}, flag.targeting || "Not set"), h("dt", {}, "Control"), h("dd", {}, variants.control || "Not set"), h("dt", {}, "Treatment"), h("dd", {}, variants.treatment || "Not set"),
        h("dt", {}, "Success"), h("dd", {}, (m.name || "Not set") + " · " + (m.direction || "lower") + " is better · MDE " + fmt(m.mde, m.unit)),
        h("dt", {}, "Cadence"), h("dd", {}, (p.cadence_hours || 24) === 24 ? "Every day" : "Every " + p.cadence_hours + " hours"), h("dt", {}, "Duration"), h("dd", {}, (p.duration_days || "—") + " days")),
      h("h4", {}, "Guardrails"), (p.guardrails || []).map((g) => h("p", { class: "small-text" }, g.name + ": breach " + g.breach_when + " " + fmt(g.threshold, g.unit) + " · " + g.how_measured)),
      h("h4", {}, "Ramp schedule · every step needs approval"), h("ol", {}, (p.ramp || []).map((r) => h("li", {}, r.percentage + "% · at least " + r.min_hours + " hours and " + fmt(r.min_sample_per_variant) + " samples per variant"))),
      h("h4", {}, "Decision rule"), h("p", {}, p.decision_rule || "Not set"), p.markdown ? md(p.markdown) : null,
    ];
  }
  // The action already carries the full answer; fit its saved copy within the guard budget.
  function fitFeedback(value, entry) {
    entry.text = Array.from(entry.text).slice(0, 100).join("");
    if (entry.by) entry.by = Array.from(entry.by).slice(0, 40).join("");
    const holder = { feedback: value.feedback || [] };
    const wrapper = jsonBytes({ feedback: [] }) - jsonBytes([]);
    fitTextList(holder, "feedback", entry, 2, RECORD_RESERVES.feedback + wrapper, "The experiment has no room for this note.");
    value.feedback = holder.feedback;
    if (jsonBytes(value) > RECORD_BUDGET) throw new Error("The experiment has no room for this note.");
  }
  function fitResponse(value) { fitTextToBytes(value, value.response, "text", CHILD_RECORD_BUDGETS.tasks, "The task has no room to save this answer."); }
  // Runs after the action request went out, so a failure here retries the note only.
  async function addFeedback(c, text, kind, draftId) {
    return saveTextEntry({ text, draftId, drafts, canWrite: client.can("write"), run, key: "fb",
      errorPrefix: "Sent to the agent, but saving the note failed: ", save: () => mutate("experiments", c.id, (v) => {
        const last = (v.feedback || []).slice(-1)[0];
        if (last && last.kind === kind && last.text === text && Date.now() - (Date.parse(last.at || "") || 0) < 5 * 60 * 1000) return null;
        v.updated_at = nowIso();
        fitFeedback(v, Object.assign({ text, at: nowIso(), kind }, viewerName() ? { by: viewerName() } : {}));
        return v;
      }) });
  }
  function discardBlocked() {
    return controlPending() || busy.has("reset") || busy.has("eval") || busy.has("rev") || busy.has("go") || unresolved.size > 0 || !!workingAction();
  }
  function changeTargetControl(c) {
    if (c.value.approved_plan) return null;
    if (ui.confirm === "reset") return confirm("Discard this target" + (c.value.plan ? " and its plan" : "") + "?", "Discard", () => resetTarget(c), discardBlocked());
    return h("button", { type: "button", "data-omnigent-requires": "write", disabled: discardBlocked(),
      onclick: () => { ui.confirm = "reset"; scheduleRender(); } }, busy.has("reset") ? "Discarding…" : "Pick a different target");
  }
  function resetTarget(c) {
    if (discardBlocked()) return;
    let attempted = false;
    let status = c.value.stage === "not_feasible" ? "not_feasible" : "saved";
    return run("reset", async () => {
      const cur = await cols.experiments.get(c.id);
      if (cur) {
        if (cur.value.approved_plan || !["new", "planned", "not_feasible"].includes(cur.value.stage)) throw new Error("This A/B test has already started or is being evaluated; it cannot be discarded.");
        status = cur.value.stage === "not_feasible" ? "not_feasible" : "saved";
        attempted = true;
        await cols.experiments.delete(c.id, { ifVersion: cur.version });
      } else if (!attempted) throw new Error("This target was already deleted.");
      setDeleted("experiments", c.id);
      if (await hasExperiment()) throw new Error("Another target exists; its suggestions were left alone.");
      for (const s of [...live.suggestions.values()]) {
        if (s.value.status !== "picked") continue;
        await mutate("suggestions", s.id, (x) => { if (x.status !== "picked") return null; x.status = status; x.updated_at = nowIso(); return x; });
      }
    });
  }
  function renderPre(c) {
    const v = c.value, out = [];
    const working = workingAction();
    const last = lastTracked("evaluate_experiment", "revise_plan", "start_experiment");
    if (working) out.push(h("div", { class: "card" }, actionStatus(working[0], { open: working[1] })));
    else if (v.stage === "evaluating") out.push(h("div", { class: "card row sub" }, h("span", { class: "spinner" }), "The agent is evaluating this target…"));
    else if (last && last.status !== "done") out.push(h("div", { class: "card" }, actionStatus(last)));
    out.push(errLine("ctl"), errLine("eval"), errLine("rev"), errLine("go"));
    out.push(mine("tasks", c).filter((t) => !waiting(t)).map((t) => [errLine("resp:" + t.id), errLine("resp:" + t.id + ":a")]));
    const needs = waitingTasks(c);
    if (needs.length) out.push(needsPanel(needs));

    if (v.stage === "new" && !working) {
      const ctxId = "ctx-eval";
      const go = () => { const params = boundParams(c, "eval", true); if (!params) return; const context = (drafts[ctxId] || "").trim(); if (context) params.context = context; return act("eval", "evaluate_experiment", params, undefined, undefined, false, undefined, preStartBinding("eval", c)); };
      out.push(h("div", { class: "card stack attn-soft" },
        h("h3", {}, "Next: check whether this test is workable"),
        h("p", { class: "sub small-text" }, "The agent checks connected flag tools, per-variant success and guardrail metrics, traffic and sample size, and whether the change can ship behind the flag. No production change happens during this check."),
        field(ctxId, { multiline: true, rows: 2, placeholder: "Anything it should know? Dashboards, commands, constraints (optional)", "data-omnigent-requires": "action" }),
        h("div", { class: "row" },
          h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: controlPending() || busy.has("eval") || busy.has("reset") || unresolved.size > 0, onclick: go }, busy.has("eval") ? "Requesting…" : "Evaluate feasibility"),
          changeTargetControl(c)),
        errLine("reset")));
    }
    out.push(evidenceCard(v));

    if (v.stage === "planned") {
      const fbId = "fb-plan";
      const hasFeedback = !!(drafts[fbId] || "").trim();
      const breachPending = ["awaiting_approval", "breached"].includes(v.guardrail_status);
      const busyAny = breachPending || shutdownPending() || controlPending() || !!working || busy.has("fb") || busy.has("rev") || busy.has("go") || busy.has("reset") || unresolved.size > 0;
      const revise = async () => {
        if (shutdownPending()) return;
        if (["awaiting_approval", "breached"].includes(v.guardrail_status)) return;
        const text = (drafts[fbId] || "").trim();
        if (!text) { errs.set("rev", { message: "Write some feedback first, or press Go." }); scheduleRender(); return; }
        const params = boundParams(c, "rev", false); if (!params) return; params.feedback = text;
        await act("rev", "revise_plan", params, undefined, () => addFeedback(c, text, "feedback", fbId), false, undefined, preStartBinding("rev", c));
      };
      const go = async () => {
        const binding = preStartBinding("go", c), issue = currentGoIssue(binding);
        if (issue) { errs.set("go", { message: issue }); scheduleRender(); return; }
        const params = boundParams(c, "go", false); if (!params) return;
        const submission = { retried: false }; goSubmission = submission;
        await act("go", "start_experiment", params, undefined, () => submission.retried ? null : addFeedback(c, "Go", "go", fbId), false, undefined, binding);
      };
      if (breachPending) out.push(h("p", { class: "error" }, "Turn the flag off or resolve the guardrail breach before changing the plan."));
      out.push(h("div", { class: "card" + (working ? "" : " attn-soft attn-target") },
        h("div", { class: "row", style: "justify-content:space-between" }, h("h3", {}, "Plan" + (v.plan && v.plan.revision ? " · revision " + v.plan.revision : "")), working || unresolved.size ? null : badge("Waiting for your go", "warn")),
        planBody(v),
        h("h4", {}, "Your call"),
        field(fbId, { multiline: true, rows: 3, placeholder: "Feedback: change metrics, ramp steps, or what happens when a guardrail breaks. Send changes with Revise; leave empty to approve this revision.", "data-omnigent-requires": "action" }),
        h("div", { class: "row", style: "margin-top:8px" },
          h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", id: "approve-plan", "data-blocked": busyAny ? "true" : "false", disabled: busyAny || hasFeedback, onclick: go }, busy.has("go") ? "Starting…" : "Go: approve this plan"),
          h("button", { type: "button", "data-omnigent-requires": "action", disabled: busyAny, onclick: revise }, busy.has("rev") ? "Sending…" : "Revise plan with feedback"),
          changeTargetControl(c)),
        h("p", { id: "plan-feedback-hint", class: "sub", hidden: !hasFeedback }, "Send this with Revise, or clear it to approve this revision"),
        errLine("fb"), errLine("reset")));
    }
    if (v.approved_plan || v.owner_session_id) out.push(safetyCard(v), h("div", { class: "notice" }, "Plan revision pending. The flag stays where it is. Guardrails are not being checked and automatic stop is off until Go approves this revision."), turnOffControl(c), errLine("off"), ...exposureView(c));
    out.push(conversationCard(h, ui.open, scheduleRender, rel, c.id, c.value.feedback, false));
    out.push(h("div", { class: "grid2" }, feasibilityCard(v), metricCard(v)));
    if (v.stage === "not_feasible") {
      const ctxId = "ctx-reeval";
      const reeval = async () => {
        const text = (drafts[ctxId] || "").trim();
        const params = boundParams(c, "eval", true); if (!params) return; if (text) params.context = text;
        await act("eval", "evaluate_experiment", params, undefined, () => text ? addFeedback(c, text, "context", ctxId) : null, false, undefined, preStartBinding("eval", c));
      };
      out.push(h("div", { class: "card stack", style: "margin-top:14px" },
        h("h3", {}, "Think it can be done?"),
        h("p", { class: "sub small-text" }, "Add missing flag access, per-variant metric queries or traffic estimates and check again. Or pick a different change."),
        field(ctxId, { multiline: true, rows: 2, placeholder: "e.g. The flag supports cohort targeting and the dashboard has a variant filter", "data-omnigent-requires": "action" }),
        h("div", { class: "row" },
          h("button", { type: "button", "data-omnigent-requires": "action", disabled: !!working || busy.has("eval") || busy.has("reset") || unresolved.size > 0, onclick: reeval }, "Re-evaluate"),
          changeTargetControl(c)),
        errLine("fb"), errLine("reset")));
    }
    return out;
  }

  function shutdownPending() {
    for (const id of ownShutdownAnswers.keys()) if (!tracked.includes(id)) ownShutdownAnswers.delete(id);
    if (busy.has("off") || unresolvedAnswers.has("off") || openAction("turn_flag_off")) return true;
    const experiment = theExperiment();
    if (!experiment || experiment.value.owner_space_id !== client.context.app.id) return false;
    return [...store.tasks.values()].some((task) => {
      const v = task.value;
      if (v.experiment_id !== experiment.id) return false;
      if (!(v.kind === "guardrail_stop" || (v.kind === "kill" && (v.to_percentage === undefined || v.to_percentage === 0)))) return false;
      const ownAction = tracked.some((id) => { const action = actions.get(id); return action && OPEN.includes(action.status) && action.action === "respond_to_task" && (ownShutdownAnswers.get(id) === task.id || action.params && action.params.task_id === task.id); });
      return v.status === "running" || ownAction || [...busy].some((key) => key.startsWith("resp:" + task.id + ":")) || unresolvedAnswers.has("resp:" + task.id + ":a");
    });
  }
  function unansweredGuardrailBreach() {
    const experiment = theExperiment();
    return !!experiment && experiment.value.guardrail_status === "awaiting_approval" && mine("tasks", experiment).some((task) => task.value.kind === "guardrail_stop" && ["todo", "needs_approval", "needs_input", "blocked"].includes(task.value.status) && !task.value.response && !answerOf(task));
  }
  function turnOffControl(c) {
    const v = c.value, observed = v.flag_state || {}, flag = (v.approved_plan || v.plan || {}).flag || {};
    const copied = !!v.owner_space_id && v.owner_space_id !== client.context.app.id;
    const binding = { experiment_id: c.id, owner_session_id: v.owner_session_id, flag_key: flag.key, population: flag.targeting, from_percentage: observed.percentage, to_percentage: 0 };
    const scopeIssue = shutdownScopeIssue(v, binding, observed);
    const available = !copied && !scopeIssue && binding.owner_session_id;
    const off = () => { if (!available || shutdownPending()) return; return act("off", "turn_flag_off", Object.assign({}, binding, { approval_id: randomId("off") })); };
    const disabled = !available || shutdownPending();
    const state = openAction("turn_flag_off") || lastTracked("turn_flag_off");
    return h("div", { class: "stack" },
      h("p", { class: "sub" }, "Approved flag: " + (flag.key || "unknown") + " · approved population: " + (flag.targeting || "unknown") + ". Observed flag: " + (observed.flag_key || "not recorded") + " · observed population: " + (observed.population || "not recorded") + "."),
      ui.confirm === "off" ? confirm("Serve control to the whole approved population for " + (flag.key || "the experiment flag") + "? Approved population: " + (flag.targeting || "unknown") + ". Observed population: " + (observed.population || "not recorded") + ". Last observed exposure " + fmt(binding.from_percentage, "%") + " at " + (when(observed.observed_at) || "an unknown time") + ". Higher live exposure will still be turned off. This approves serving control only.", "Turn off", off, disabled) : h("button", { type: "button", class: "danger", "data-omnigent-requires": "action", disabled, onclick: () => { ui.confirm = "off"; scheduleRender(); } }, "Turn the flag off"),
      copied ? h("p", { class: "error" }, "This copy has not been adopted. Resume to adopt it before turning the flag off.") : scopeIssue ? h("div", {}, h("p", { class: "error" }, scopeIssue), h("button", { type: "button", "data-omnigent-requires": "action", disabled: busy.has("scope") || !!openAction("resolve_scope"), onclick: () => act("scope", "resolve_scope", { experiment_id: c.id }) }, "Review live targeting"), errLine("scope"), actionStatus(openAction("resolve_scope") || lastTracked("resolve_scope"))) : !available ? h("p", { class: "sub" }, "Read the experiment flag state before approving a turn-off.") : null,
      state ? h("div", {}, h("p", { class: "sub" }, "Turn-off request status. A finished request does not confirm control was served; read its summary and observed state."), actionStatus(state, { open: "Turning the experiment flag off…" })) : null);
  }
  function exposureView(c) {
    const v = c.value, out = [], flag = v.flag_state || {}, p = v.approved_plan || v.plan || {};
    out.push(h("div", { class: "card" }, h("h3", {}, "Running state"), h("dl", { class: "kv" },
      h("dt", {}, "Ramp step"), h("dd", {}, isNum(v.current_step) ? (v.current_step + 1) + ((p.ramp || []).length ? " of " + p.ramp.length : " · plan awaiting approval") : "Awaiting first approval"),
      h("dt", {}, "Last observed flag"), h("dd", {}, isNum(flag.percentage) ? flag.percentage + "% · " + when(flag.observed_at) : "Not observed"),
      h("dt", {}, "Guardrails"), h("dd", {}, v.guardrail_status || "unknown"),
      h("dt", {}, "Last check"), h("dd", {}, when(v.last_check_at) || "None yet"),
      h("dt", {}, "Next check"), h("dd", {}, when(v.next_check_at) || "No schedule confirmed")), flag.note ? h("p", {}, flag.note) : null));
    if (v.readout) { const r = v.readout, m = p.success_metric || {};
      out.push(h("div", { class: "card" }, h("h3", {}, "Readout · " + (r.recommendation || "pending")),
        h("p", {}, r.summary || ""), h("p", {}, "Effect: " + fmt(r.effect, m.unit) + " · interval [" + fmt(r.lower, m.unit) + ", " + fmt(r.upper, m.unit) + "] " + (r.confidence || "")), h("p", {}, r.guardrails || ""), h("p", { class: "sub" }, "This is a recommendation, not permission to ship or kill."))); }
    for (const series of mine("series", c)) out.push(h("section", { class: "card" }, h("h3", {}, (series.value.role === "guardrail" ? "Guardrail · " : "Success · ") + series.value.name),
      series.value.role === "guardrail" ? h("p", { class: "sub" }, "Breach " + (series.value.breach_when || "above") + " " + fmt(series.value.threshold, series.value.unit) + " in either variant") : null,
      h("div", { class: "grid2" }, chartCard(seriesStats(series, "control")), chartCard(seriesStats(series, "treatment")))));
    return out;
  }

  // ----- experiment view -----
  function renderRunning(c) {
    const v = c.value, out = [];
    const ctl = openAction("control_experiment"), start = openAction("start_experiment");
    const control = (command) => {
      if (command === "resume" && v.approved_at && v.owner_space_id === client.context.app.id) {
        const issue = planCadenceIssue(v.approved_plan || v.plan); if (issue) { errs.set("ctl", { message: issue }); scheduleRender(); return; }
      }
      return act("ctl", "control_experiment", { experiment_id: c.id, command });
    };
    const ctlBusy = controlPending() || shutdownPending() || !!start || busy.has("rev") || unresolved.size > 0;
    const copied = !!v.owner_space_id && v.owner_space_id !== client.context.app.id;
    const buttons = [];
    if (v.stage === "running" && !copied) buttons.push(ui.confirm === "pause" ? confirm("Pause monitoring? The flag stays where it is, guardrails are not checked, and automatic stop is suspended.", "Pause monitoring", () => control("pause"), ctlBusy) : h("button", { type: "button", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => { ui.confirm = "pause"; scheduleRender(); } }, "Pause"));
    if (v.stage === "paused" || (copied && v.stage === "running")) buttons.push(h("button", { type: "button", class: "primary", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => control("resume") }, "Resume"));
    if (v.stage !== "done") buttons.push(ui.confirm === "stop" ? confirm("Stop monitoring and write the readout? The flag is NOT turned off by this control.", "Stop", () => { if (!ctlBusy) return control("stop"); }, ctlBusy) : h("button", { type: "button", class: "danger", "data-omnigent-requires": "action", disabled: ctlBusy, onclick: () => { ui.confirm = "stop"; scheduleRender(); } }, "Stop"));
    out.push(h("div", { class: "row", style: "margin-bottom:12px" }, buttons, v.status_note ? h("span", { class: "sub" }, v.status_note) : null));
    if (ctl || start) out.push(actionStatus(ctl || start));
    out.push(turnOffControl(c), errLine("off"), errLine("check"), errLine("ctl"), errLine("rev"), errLine("fb"), errLine("go"));
    if (["running", "paused"].includes(v.stage) && !copied) out.push(h("button", { type: "button", "data-omnigent-requires": "action", disabled: !!openAction("check_experiment") || busy.has("check"), onclick: () => act("check", "check_experiment", { experiment_id: c.id }) }, "Check now"));
    if (copied) out.push(h("div", { class: "notice" }, "Copied A/B test. Source timers and approvals are not used here. Resume first revalidates the flag and plan; it cannot change the flag."));
    if (v.stage === "paused" || v.stage === "done") out.push(h("div", { class: "notice" }, "Monitoring is " + (v.stage === "done" ? "stopped" : "paused") + ". The flag may still expose treatment. Turning it off needs an approved task."));
    const needs = waitingTasks(c);
    if (needs.length) out.push(needsPanel(needs));
    out.push(safetyCard(v));
    out.push(...exposureView(c));
    const steps = mine("steps", c).sort((a,b) => a.value.step - b.value.step);
    out.push(h("div", { class: "grid2", style: "margin-top:14px" }, h("div", { class: "card" }, h("h3", {}, "Ramp-step history"), steps.length ? steps.map((s) => h("div", Object.assign({ class: "item" }, refAttrs("steps", s, "Ramp step")), h("strong", {}, "Step " + (s.value.step + 1) + " · " + s.value.percentage + "% · " + s.value.status), h("p", {}, s.value.note || ""), h("p", { class: "sub" }, "Samples: " + fmt(s.value.control_n) + " control / " + fmt(s.value.treatment_n) + " treatment"))) : h("p", { class: "muted" }, "The first step waits for your approval.")), tasksCard(c)));
    if (v.stage !== "done") {
      const fbId = "fb-running";
      const breachWaiting = ["awaiting_approval", "breached"].includes(v.guardrail_status);
      const revise = () => { if (breachWaiting || shutdownPending()) return; const text = (drafts[fbId] || "").trim(); if (!text) { errs.set("rev", { message: "Write the requested plan change first." }); scheduleRender(); return; }
        const params = boundParams(c, "rev", false); if (!params) return; params.feedback = text;
        return act("rev", "revise_plan", params, undefined, () => addFeedback(c, text, "feedback", fbId), false, undefined, preStartBinding("rev", c)); };
      out.push(h("div", { class: "card stack", style: "margin-top:14px" }, h("h3", {}, "Change the plan"), h("p", { class: "sub" }, "Feedback pauses monitoring and creates a new revision for Go. It does not change the flag."), breachWaiting ? h("p", { class: "error" }, "Turn the flag off or resolve the guardrail breach before changing the plan.") : null, field(fbId, { multiline: true, disabled: breachWaiting, maxlength: 4000, "data-omnigent-requires": "action", placeholder: "Change metrics, ramp steps, or what happens when a guardrail breaks" }), h("button", { type: "button", "data-omnigent-requires": "action", disabled: breachWaiting || ctlBusy || busy.has("fb"), onclick: revise }, "Revise plan with feedback")));
    }
    out.push(conversationCard(h, ui.open, scheduleRender, rel, c.id, v.feedback, true), detailsBox("plan", "Plan · revision " + ((v.plan || {}).revision || "—"), planBody(v)), feasibilityCard(v, true));
    return out;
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
  function raisesExposure(value) {
    return ["ramp", "ship", "deploy"].includes(value.kind) || isNum(value.to_percentage) && value.to_percentage > 0 && (!isNum(value.from_percentage) || value.to_percentage > value.from_percentage);
  }
  async function respondTask(t, decision, text) {
    const binding = {};
    for (const name of ["flag_key", "population", "owner_session_id", "from_percentage", "to_percentage", "plan_revision", "step"]) if (t.value[name] !== undefined) binding[name] = t.value[name];
    if (decision === "approve" && ["guardrail_stop", "kill"].includes(t.value.kind)) {
      const experiment = live.experiments.get(t.value.experiment_id);
      const value = experiment ? experiment.value : {}, flag = (value.approved_plan || value.plan || {}).flag || {};
      for (const [name, fallback] of Object.entries({ flag_key: flag.key, population: flag.targeting, owner_session_id: value.owner_session_id, to_percentage: 0 })) if (binding[name] === undefined) binding[name] = fallback;
      if (binding.from_percentage === undefined && value.flag_state) binding.from_percentage = value.flag_state.percentage;
      const issue = shutdownScopeIssue(value, binding, value.flag_state);
      if (issue || binding.to_percentage !== 0) { errs.set("resp:" + t.id, { message: (issue ? issue + " Use Review live targeting or ask the space session to resolve the scope." : "") || "Refused: a shutdown may only serve control to the whole approved population." }); scheduleRender(); return; }
    }
    if (decision === "approve" && raisesExposure(t.value) && (shutdownPending() || unansweredGuardrailBreach())) return;
    const key = "resp:" + t.id;
    const question = taskQuestion(t.value);
    const response = { decision, text: text || "", answer_id: randomId("answer"), at: nowIso() };
    const by = viewerName(); if (by) response.by = by;
    // Request first (the host accepts an action only right after the click), then record the answer.
    await act(key + ":a", "respond_to_task", { task_id: t.id, decision, text: text || "", asked_at: t.value.asked_at || "", answer_id: response.answer_id, question: questionDigest(question), ...binding }, undefined, async () => {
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
  function chartCard(st) {
    const key = "table-" + st.series.id + "-" + st.variant;
    const title = st.variant === "control" ? "Control" : "Treatment";
    const head = h("div", { class: "row", style: "justify-content:space-between" }, h("h4", {}, title + " · latest " + fmt(st.latest, st.unit)),
      h("button", { type: "button", class: "small", "aria-pressed": ui.open[key] ? "true" : "false", onclick: () => { ui.open[key] = !ui.open[key]; scheduleRender(); } }, ui.open[key] ? "Chart" : "Table"));
    const table = () => h("div", { style: "overflow:auto;max-height:320px" }, h("table", { class: "data" }, h("thead", {}, h("tr", {}, ["Check", "When", "Value", "Sample", "Step"].map((label) => h("th", {}, label)))),
      h("tbody", {}, st.pts.map((p,i) => h("tr", {}, h("td", {}, i + 1), h("td", {}, when(p.at)), h("td", {}, fmt(p.value, st.unit)), h("td", {}, fmt(p[st.variant + "_n"])), h("td", {}, p.step + 1))))));
    return h("div", {}, head, st.pts.length ? (ui.open[key] ? table() : h("div", { class: "chart-box", "data-chart": st.series.id, "data-variant": st.variant, role: "img", "aria-label": st.name + " · " + title + ", " + st.pts.length + " checks. Table view available." })) : h("p", { class: "muted" }, "No measurements yet."));
  }
  function drawCharts() { for (const box of document.querySelectorAll("[data-chart]")) drawChart(box); }
  function drawChart(box) {
    const s = store.series.get(box.dataset.chart);
    if (!s) return;
    const st = seriesStats(s, box.dataset.variant), pts = st.pts;
    if (!pts.length) return;
    const W = Math.max(240, box.clientWidth || 400), H = 200, m = { l: 52, r: 76, t: 20, b: 28 };
    const pw = W - m.l - m.r, ph = H - m.t - m.b;
    const values = (s.value.points || []).slice(-120).flatMap((p) => [p.control, p.treatment]).filter(isNum);
    if (isNum(st.threshold)) values.push(st.threshold);
    const { lo, hi, scale } = chartHelpers.metricChartBounds(values);
    const x = (i) => pts.length === 1 ? m.l + pw / 2 : m.l + i * pw / (pts.length - 1);
    const yScaled = (v) => m.t + (hi - v) * ph / (hi - lo);
    const y = (v) => yScaled(v / scale);
    let svg = '<svg width="100%" height="200" viewBox="0 0 ' + W + ' ' + H + '">';
    for (const t of chartHelpers.niceTicks(lo, hi, 4).filter((t) => t >= lo && t <= hi && isNum(t * scale))) {
      svg += '<line x1="' + m.l + '" x2="' + (W-m.r) + '" y1="' + yScaled(t) + '" y2="' + yScaled(t) + '" stroke="var(--grid)"/>';
      svg += '<text x="' + (m.l-6) + '" y="' + (yScaled(t)+4) + '" text-anchor="end" fill="var(--text-2)" font-size="11">' + esc(fmt(t*scale)) + '</text>';
    }
    for (const ref of chartHelpers.metricChartReferences({ threshold: st.threshold })) {
      svg += '<line x1="' + m.l + '" x2="' + (W-m.r) + '" y1="' + y(ref.v) + '" y2="' + y(ref.v) + '" stroke="var(--ref)" stroke-width="1.5" stroke-dasharray="' + ref.dash + '"/>';
      svg += '<text x="' + (W-m.r+4) + '" y="' + y(ref.v) + '" fill="var(--text-2)" font-size="10">Threshold</text>';
      svg += '<text x="' + (W-m.r+4) + '" y="' + (y(ref.v)+12) + '" fill="var(--text-2)" font-size="10">' + esc(fmt(ref.v, st.unit)) + '</text>';
    }
    const path = pts.map((p,i) => (i ? 'L' : 'M') + x(i) + ' ' + y(p.value)).join('');
    svg += '<path d="' + path + '" fill="none" stroke="var(--series-1)" stroke-width="2"/>';
    pts.forEach((p,i) => { svg += '<circle cx="' + x(i) + '" cy="' + y(p.value) + '" r="4" fill="var(--series-1)" stroke="var(--surface)" stroke-width="2"/>'; });
    for (const i of [...new Set([0, Math.round((pts.length-1)/2), pts.length-1])]) svg += '<text x="' + x(i) + '" y="' + (H-8) + '" fill="var(--text-2)" text-anchor="middle" font-size="11">#' + (i+1) + '</text>';
    svg += '<line class="xh" x1="0" x2="0" y1="' + m.t + '" y2="' + (H-m.b) + '" stroke="var(--muted)" visibility="hidden"/>';
    svg += '<rect class="hit" x="' + m.l + '" y="0" width="' + pw + '" height="' + H + '" fill="transparent"/></svg>';
    box.innerHTML = svg;
    const tip = h("div", { class: "tooltip", role: "status" }); box.append(tip);
    const hit = box.querySelector(".hit"), crosshair = box.querySelector(".xh");
    hit.addEventListener("mousemove", (event) => {
      const mx = (event.clientX - box.getBoundingClientRect().left) * W / (box.clientWidth || W);
      const i = pts.length === 1 ? 0 : Math.max(0, Math.min(pts.length-1, Math.round((mx-m.l)*(pts.length-1)/pw))), p = pts[i];
      crosshair.setAttribute("x1", x(i)); crosshair.setAttribute("x2", x(i)); crosshair.setAttribute("visibility", "visible");
      tip.replaceChildren(h("strong", {}, st.variant + " · " + fmt(p.value, st.unit)), h("div", {}, when(p.at) + " · step " + (p.step+1)), h("div", {}, "Sample " + fmt(p[st.variant+"_n"])), p.note ? h("div", {}, p.note) : null);
      tip.style.display = "block"; tip.style.left = Math.max(0, Math.min(x(i), W-tip.offsetWidth)) + "px"; tip.style.top = "0px";
    });
    hit.addEventListener("mouseleave", () => { tip.style.display = "none"; crosshair.setAttribute("visibility", "hidden"); });
  }
  let lastW = 0;
  if (typeof ResizeObserver === "function") new ResizeObserver(() => { const w = document.getElementById("main").clientWidth; if (Math.abs(w - lastW) > 4) { lastW = w; drawCharts(); } }).observe(document.getElementById("main"));

  setInterval(scheduleRender, 60000); // keep "x minutes ago" fresh
  scheduleRender();
})();
`;

export const AB_TESTER_HTML = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="omnigent-template" content="ab-tester">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="claude:viewport-fit-sides" content="cover">
<title>A/B tester</title>
<style>${PAGE_STYLE}</style>
</head>
<body>
${PAGE_BODY}
<script>${PAGE_SCRIPT}</script>
</body>
</html>
`;

export const AB_TESTER_GUIDE = [
  "# A/B tester",
  "",
  "One A/B test per space. Update records, not HTML. Investigate read-only before Go. Go covers scheduled metric reads; changing shared systems still needs approval.",
  "",
  "## Single-owner A/B test",
  "",
  "Before Go with no owner, handle evaluation/plans/input here. Go records owner_session_id/owner_space_id. Verify ownership with sys_session_get_info and that loop_session_id is a direct child. Refuse other/missing owners: no work, new loops or timer cancellation. Only the owner replaces a confirmed ended loop; send refusal proves nothing. Rules are not server-enforced. On refusal clear only matching nonempty response.answer_id and params.answer_id, with if_version/conflict re-read.",
  "",
  "A differing owner_space_id marks a copy. Never message the source loop or cancel its timers. With if_version clear both timer IDs and loop_session_id without sys_timer_cancel. Clear tasks' session_id/responses; running becomes todo, flag tasks become blocked with fresh asked_at/options; rewrite shutdown ask/detail and canonical bindings for the local owner before reapproval. Set local owner_session_id/owner_space_id, pause and record feedback/status_note. Retain approved_plan for shutdown scope (snapshot plan there if absent), but clear approved_at and require Go again. Later draft edits never retarget this snapshot. Missing owner_space_id proves nothing. Re-read conflicts and refuse other owners. Resume revalidates and returns to planned without approval. Relay answers without a loop through a new paused child, never resuming work.",
  "",
  "## Workable check and plan",
  "",
  "evaluate_experiment requires experiment_id and plan_revision (0 before a plan); refuse stale/missing bindings, running/paused or approved_plan. Read-only checks: connected percentage/cohort flag targeting; success and EVERY guardrail metric readable per variant with samples; traffic/duration supported by a rough power or sample-size estimate; code can ship behind the flag. Write feasibility checks, sample_estimate and unblockers; missing essentials mean not_feasible, never invented metrics.",
  "",
  "Plan: hypothesis; flag key/targeting/code; control/treatment; success metric direction/unit/MDE/query; 1–5 guardrail thresholds and breach directions; up to 8 ramps with min_hours/min_sample_per_variant; duration, cadence (1–277 hours, default 24) and uncertainty/stopping decision rule. Check assignment, freshness and sample-ratio mismatch. Unknown data pauses/asks. Testing stays at 50% or less; shipping requires approval.",
  "",
  "Cap each plan at 7,168 compact UTF-8 JSON bytes BEFORE writing/Go. Per-field compact-JSON byte reserves: description 2,048; evidence 1,536; feasibility 2,560; readout 3,072; feedback 512; status_note 256; all remaining metadata together 2,048. Whole experiment record limit: 26,624 bytes. Trim description, evidence, feasibility, readout, oldest feedback and status notes to these reserves before writing; use concise references. Never silently truncate safety settings. Refuse oversized safety settings and revise before Go.",
  "",
  "Start plan.revision at 1; increment on EVERY change and never reuse it. Rename only a default-named space. revise_plan requires matching experiment/revision and owner. Refuse while guardrail_status is awaiting_approval or breached: resolve the breach or turn off first. Refuse Go/revision while a local shutdown is claimed; preserve canonical scope until its outcome is reconciled. Otherwise pause monitoring and leave the flag unchanged. Skip pending ramp/increase tasks and clear their responses; do NOT re-ask against an unapproved revision. Ask replacements only after Go. Preserve guardrail_stop and kill-to-zero/control tasks unchanged and executable: they are independent of plan revision. Return to planned with feedback. The old snapshot is display-only; no monitoring or automatic stop uses a pending revision. Show last exposure, step, guardrail status and charts, and say guardrails are not checked and automatic stop is off until Go.",
  "",
  "## Guardrail stop authorization",
  "",
  "guardrail_action defaults to ask_first, including when absent. Only the person can choose stop_automatically; never infer it from urgency, worker advice, prior experiments or a draft edit. Show Ask me first (default) or Stop on its own in the plan they approve. Feedback changes the revision and requires Go. start_experiment requires BOTH experiment_id and plan_revision to match the current planned record. Refuse BEFORE starting if params.note asks for ANY plan change; tell the person to send it with Revise. Never ignore a note contradicting the displayed plan. Go with page feedback text is disabled: Send this with Revise, or clear it to approve this revision.",
  "",
  "With if_version save a deep copy of that exact plan in approved_plan and approved_at, plus ownership. Re-read and recheck conflicts or stale/missing bindings; ask for Go again. Go approves the plan, not a ramp. Honor stop_automatically ONLY from approved_plan.guardrail_action, with running stage, approved_plan.revision equals plan.revision, nonempty approved_at and local ownership, re-read immediately before the emergency write. Never use plan.guardrail_action alone. A pending revision, pause or ownership change revokes standing auto-stop, NOT an explicit approved turn-off.",
  "",
  "On ask_first breach, the loop reports immediately to the owning space session; that space session pauses monitoring, cancels its OWN two timers and sets guardrail_status awaiting_approval. Raise a needs_approval guardrail_stop task, copying canonical flag_key and population from approved_plan.flag (plan.flag if absent), owner_session_id and to_percentage: 0. Every shutdown task must store these fields. The flag stays where it is until the person approves; warn that exposure continues and automatic checks are suspended. For a valid approved automatic stop, immediately serve control to the whole approved population, read back and report to the space session to pause and cancel its OWN timers. Record variants, values, threshold, times and observed outcome; create a reporting task. Failed/unverified writes become blocked urgent tasks, never reported as stopped.",
  "",
  "## Resolving targeting drift",
  "",
  "A scope refusal must offer Review live targeting (resolve_scope). Inspect read-only and raise needs_input: keep approved scope, review verified live targeting, or leave unchanged. Choosing the verified rule permits DRAFT-only correction despite the breach lock: increment revision, retain approved scope, set guardrails unknown/stage planned and automatic stop off; cancel local timers. Require Go for the corrected plan, then fresh shutdown approval. Never treat an input answer as an off-scope flag approval.",
  "",
  "## Explicit turn-offs in every stage",
  "",
  "A shutdown ONLY serves control to the whole approved population, never a ramp, flag removal or scope change. Preserve guardrail_stop and kill-to-control approvals across revisions and Stop, honoring them in ANY stage. Do NOT require a matching plan revision or a running stage for a shutdown. Derive canonical flag_key/population ONLY from approved_plan.flag, or plan.flag if nothing is approved, NEVER flag_state. Before any external read/write, refuse and ask if params, task or live key/population differ from this canonical scope. Verify owner. from_percentage is INFORMATION ONLY: even higher live exposure MUST still be turned off, not re-confirmed; report the difference. Skip outstanding exposure-increasing approvals, including approved-but-unapplied ramps, and serialize flag writes. After verified control delivery record flag_state/guardrail_status stopped; running becomes paused, planned/done stay. Copied approvals are never authority.",
  "",
  "Turn the flag off requires inline confirmation showing approved and observed population and observed_at. Its approval_id authorizes ONLY serving control to the whole approved population, respecting flag polarity; to_percentage 0 encodes no treatment, not a literal reversed-polarity write. Claim/dedupe a shutdown task with if_version and verify the outcome. No other flag change is allowed without an approved needs_approval task: first allocation, each ramp, non-shutdown reductions, restarts, 100% and removal all wait. Pause, Resume, Stop, free text or Go do not approve flag changes. Merges/deployments need separate approval.",
  "",
  ...waitingOnPersonGuide({
    additionalWaitingClause: "; a planned experiment shows the plan waiting for Go",
    afterQuestionCheck: "The loop and worker repeat these checks before acting. ",
    legacyAnswerQualifier: "for read-only tasks only when",
    preStartAnswer:
      "Before the FIRST Go (no owner) require answer_id; apply input to feasibility/draft, increment revision if changed and do not start work. An owned planned experiment is NOT pre-Go: route shutdown approvals through the owner/loop, without revision or stage checks. ",
  }),
  "Flag tasks require decision approve and a matching nonempty answer_id; answer and reject never authorize it. Shutdowns compare owner and canonical flag_key/population only; from_percentage, step and plan_revision are informational, not blockers. Ramp and ship execution require nonempty approved_at. Non-shutdown changes compare ALL supplied bindings to the task and fresh approved revision/step/stage/allocation. Repeat bindings in ask/detail. Claim a waiting task running with if_version; non-shutdown conflicts/drift reask. Read back lost receipts. A step never approves later steps. A guardrail breach invalidates outstanding ramp approvals, NEVER approved shutdowns. A refused approved shutdown task becomes blocked with reason/next step (resolve_scope), or skipped; never leave needs_approval with an approve response.",
  "",
  "## Loop and schedule",
  "",
  "Go creates the loop and FIRST ramp approval, no flag change. The top-level space session, NOT the loop, sets sys_timer_set with seconds cadence_hours * 3600, repeat true; save check_timer_id and next_check_at. Default cadence is daily (86400 seconds). Timers persist only for top-level sessions; the server refuses intervals below 120 seconds or above 1,000,000 seconds. Cadence is capped at 277 hours. If unavailable, durable is false or creation fails, report status_note and a blocked task, never pretend a schedule exists. Keep both timers. Pause and Stop cancel BOTH and clear IDs; Resume resets them only with approved_at/current plan. The loop reports breach/completion to the space session, which cancels its OWN timers. Copies never cancel source timers.",
  "",
  "Scheduled checks require owner, running stage and current approval. Check now while paused is READ-ONLY: no ramp/auto-stop/resume; fresh passing guardrails clear a rejected breach to ok, leave paused and allow Revise/Resume. Rejecting a guardrail_stop only skips that task, not this recovery path; persistent/unknown breaches stay blocked. Read canonical scope and both variants over identical windows/sample units. One loop writer appends bounded points and last_check_at. Evaluate guardrails FIRST, then min_hours and BOTH variants' achieved samples. Scope drift pauses/asks, never silently restores. Passing complete steps ask ONE next-ramp approval. Avoid double-counting windows; revised Go asks fresh ramp tasks.",
  "",
  "At final completion or budget expiry write readout: effect in success-metric units with lower/upper uncertainty interval and confidence/method, samples/windows, all guardrail results/missingness and ship/kill/inconclusive recommendation. No early-peeking wins; insufficient data is inconclusive. Ask the space session to pause/cancel timers. Final actions require approval under the shutdown rules above. Open implementation/cleanup PRs and drive review/CI to merge-ready; merging/deploying wait. Verify outcomes before done. Stop writes a readout, preserves shutdown tasks and warns exposure remains; offer Turn the flag off.",
  "",
  "## Collections and retention",
  "",
  "Enforce collection/byte limits: one experiment; suggestions 30 open/100 retained, dedupe/trim dismissed; series 6 metrics/120 points; steps 8 upserted indices; tasks 40 per waiting status/100 retained, trim terminal only. Children reference experiment_id with cascade. Use UTC and conditional conflict re-read. Conversation keeps two short notes; requests retain full text. Child caps (compact UTF-8): series/tasks 26,624 bytes; tasks before response 20,480. Before writing, shorten labels/notes/old task result/detail or thin older points, preserving the newest observation. Trim its annotation if needed, not its value. Question edits need fresh asked_at/approval.",
  "",
  ...workingInParallelGuide({
    coordinator: "loop",
    sharedRecords: "the experiment, series and steps",
    additionalBullets: ["Never run flag writes in parallel or expand approval scope."],
  }),
  ...checkingForStallsGuide({
    templateName: "A/B tester",
    coordinator: "loop",
    workUnit: "A/B test",
    startCondition: "starts or resumes",
    stopCondition: "is paused, stopped or done",
    staleSigns: "late checks, uncertain flag writes, stale tasks, or PRs waiting on review/CI",
  }),
  "Preview/example use made-up in-memory data with action/write controls off.",
].join("\n");

const boundPlanParams = {
  type: "object",
  additionalProperties: false,
  required: ["experiment_id", "plan_revision"],
  properties: {
    experiment_id: id(100),
    plan_revision: { type: "integer", minimum: 1 },
    request_id: id(100),
  },
};
export const AB_TESTER_REVISION: CreateSpaceRevisionRequest = {
  html: AB_TESTER_HTML,
  sdk_version: 1,
  capabilities: ["data.read", "data.write"],
  collections: {
    experiments: AB_TESTER_EXPERIMENT_SCHEMA,
    suggestions: AB_TESTER_SUGGESTION_SCHEMA,
    tasks: AB_TESTER_TASK_SCHEMA,
    series: AB_TESTER_SERIES_SCHEMA,
    steps: AB_TESTER_STEP_SCHEMA,
  },
  guide: AB_TESTER_GUIDE,
  constraints: [
    {
      name: "one_experiment",
      kind: "max_records",
      collection: "experiments",
      max: 1,
      message: "One A/B test per space. Create another A/B tester for a different change.",
    },
    {
      name: "open_suggestions",
      kind: "max_records",
      collection: "suggestions",
      where: { status: "open" },
      max: 30,
    },
    { name: "retained_suggestions", kind: "max_records", collection: "suggestions", max: 100 },
    ...["needs_approval", "needs_input", "blocked"].map((status) => ({
      name: "waiting_" + status,
      kind: "max_records" as const,
      collection: "tasks",
      where: { status },
      max: 40,
    })),
    { name: "retained_tasks", kind: "max_records", collection: "tasks", max: 100 },
    { name: "bounded_metrics", kind: "max_records", collection: "series", max: 6 },
    { name: "bounded_steps", kind: "max_records", collection: "steps", max: 8 },
    ...["tasks", "series", "steps"].map((collection) => ({
      name: collection + "_experiment",
      kind: "reference" as const,
      collection,
      field: "experiment_id",
      target: "experiments",
      on_delete: "cascade" as const,
    })),
  ],
  actions: [
    {
      name: "scan_sessions",
      description:
        "Read up to 30 recent sessions from the last two weeks, preferring this space's project and skipping its own sessions. Use titles, journals or a few last messages. Suggest up to five production A/B candidates (such as a local win needing a production check), with hypothesis, code or flag and minimal cited evidence. Honor params.hint. Dedupe every suggestion status and the selected experiment. Keep at most 30 open and 100 total suggestions, deleting oldest dismissed entries first. Create suggestions with title, description, evidence and status open. No code, flag or shared-system changes; do not touch experiments. Report the candidates or missing context.",
      params: { type: "object", additionalProperties: false, properties: { hint: text(500) } },
    },
    {
      name: "evaluate_experiment",
      description:
        "Refuse if running, paused or approved_plan exists. Read the one experiment. Require experiment_id and plan_revision to match (0 means no plan yet); on missing or stale bindings refuse without changing it, append agent feedback and report done. With if_version set evaluating, then perform the guide's read-only workable check: connected targeting tools, per-variant success and EVERY guardrail, traffic/sample estimate and flag coverage. Write feasibility and either not_feasible plus unblockers or the structured plan and planned. Default guardrail_action to ask_first; only an explicit choice from the person may propose stop_automatically. Increment plan revision, never reuse it. No flag, code, deployment or shared-system changes. Re-read and recheck the experiment after conflicts. Include params.context and record what it changed. Ignore request_id, used only for request identity.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["experiment_id", "plan_revision"],
        properties: {
          experiment_id: id(100),
          plan_revision: { type: "integer", minimum: 0 },
          context: text(4000),
          request_id: id(100),
        },
      },
    },
    {
      name: "revise_plan",
      description:
        "Require params.experiment_id and params.plan_revision to match the current experiment and plan; stale or missing bindings mean refuse without changing the plan. Check the owner and copy rules. Apply params.feedback read-only. If already active, pause monitoring and cancel both local timers, leaving the flag unchanged. Refuse revisions during awaiting_approval/breached guardrails. Increment plan.revision, skip pending ramp tasks and ask replacements only after Go. Preserve guardrail_stop and kill-to-zero/control tasks unchanged and executable in ANY stage, even pending Go; they use live bindings, not plan revision. Return to planned; write agent feedback. Only the person's explicit choice may set stop_automatically. The draft NEVER authorizes a stop; the old approved snapshot is display-only while a revision waits for Go. Use if_version and re-read/recheck on conflict. Ignore request_id.",
      params: {
        ...boundPlanParams,
        required: ["experiment_id", "plan_revision", "feedback"],
        properties: { ...boundPlanParams.properties, feedback: text(4000) },
      },
    },
    {
      name: "start_experiment",
      description:
        "The person pressed Go. Require BOTH experiment_id and plan_revision to match the current planned record; on missing/stale bindings leave it unchanged and ask for Go again. Apply owner/copy rules. Refuse Go while a locally claimed shutdown is pending; preserve its canonical scope. Read and validate the complete visible plan, capped at 7,168 compact UTF-8 bytes with all record-field reserves, and the combined record budget. With if_version deep-copy that exact plan into approved_plan, set approved_at, owner_session_id, owner_space_id and running. Re-read and recheck on conflict. Only approved_plan.guardrail_action can authorize stop_automatically; never a draft or params.note. Start one direct child loop and save loop_session_id. In the top-level owning SPACE session set the repeating cadence timer check_timer_id (daily by default) and separate hourly stall_timer_id, following the guide's durability checks. Create the first ramp's needs_approval task, or resume read-only monitoring of an already-approved live step after a revised plan. Go does NOT change the flag or approve any ramp. Report missing tools, durable:false or refused timer creation; never claim a durable schedule when it failed. If params.note asks for ANY plan change, refuse without starting and tell the person to send it with Revise; never ignore contradictory feedback.",
      params: {
        ...boundPlanParams,
        properties: { ...boundPlanParams.properties, note: text(4000) },
      },
    },
    {
      name: "respond_to_task",
      description:
        "Apply owner/copy and pre-Go rules. Verify asked_at and question digest as in the guide; refuse stale/missing binding or a changed question. Persist the first response with answer_id using if_version; re-read on conflict. Act only on the matching authoritative answer_id. Before first Go apply input only, bumping changed plans. Afterwards route space session -> loop -> worker via sys_session_send; each rechecks. Refusal removes only a response with matching nonempty answer_id. Every new shutdown task must copy canonical flag_key/population, owner_session_id and to_percentage: 0. For older tasks only, fill missing binding fields from the canonical plan; refuse explicit mismatches. For every shutdown derive canonical scope from approved_plan.flag (plan.flag only if nothing is approved). On scope mismatch refuse and follow the guide’s resolve_scope input path. Never use flag_state as scope authority. from_percentage is informational; higher live exposure still turns off. Supersede outstanding ramp approvals. Compare all non-shutdown bindings to the authoritative task and live state. Flag changes require decision approve and a conditional task claim; exposure-increasing changes also require current stage/approved revision. Pure guardrail_stop and kill-to-zero/control bypass stage and plan revision checks in ANY stage, including done or pending Go, using owner and canonical flag_key/population, with from_percentage/step/plan_revision informational and never exposure equality preconditions; preserve these tasks across revisions. answer or reject is not approval. A ramp approval covers ONE step, never later ramps, ship or kill. Breaches invalidate outstanding ramps. Missing/stale authorization means pause and reask, not act. Ramp and ship execution require nonempty approved_at. Refused approved shutdown tasks become blocked with reason/next step (resolve_scope), or skipped; never leave needs_approval with an approve response.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["task_id", "decision", "answer_id", "question"],
        properties: {
          flag_key: text(200),
          population: text(600),
          owner_session_id: text(100),
          from_percentage: { type: "number", minimum: 0, maximum: 100 },
          to_percentage: { type: "number", minimum: 0, maximum: 100 },
          plan_revision: { type: "integer", minimum: 1 },
          step: { type: "integer", minimum: 0, maximum: 7 },
          task_id: id(100),
          decision: oneOf("approve", "reject", "answer"),
          text: text(4000),
          asked_at: time,
          question: text(64),
          answer_id: id(100),
        },
      },
    },
    {
      name: "control_experiment",
      description:
        "Require params.experiment_id to match. Verify owner_session_id and the direct-child loop; refuse other owners without starting loops, doing work or cancelling timers. Adopt copies safely per guide, clearing source timer IDs without cancelling them or messaging the source. pause: stop after the current read, set paused and cancel BOTH check_timer_id and stall_timer_id. resume: revalidate live flag, guardrails and current approved plan before setting running, continuing/replacing only this owner's ended child and resetting BOTH timers; if approved_at is missing return to planned; a retained scope snapshot alone is not approval. A rejected breach may be cleared by a fresh passing read-only Check now while paused; never resume before it clears or with stale approval. stop: cancel both timers, stop the local loop, write a readout and set done; preserve pending shutdown tasks and warn if treatment remains exposed. None of these controls changes a flag. Every non-emergency flag change needs an approved task. Use if_version and re-read on conflict.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["experiment_id", "command"],
        properties: { experiment_id: id(100), command: oneOf("pause", "resume", "stop") },
      },
    },
    {
      name: "turn_flag_off",
      description:
        "The person explicitly confirmed Turn the flag off. This approval permits ONLY serving control to the whole approved population, never a literal 0% write with reversed polarity. Honor it in ANY stage without a plan-revision check. Before reading or writing a flag, derive the canonical key/population ONLY from approved_plan.flag, or plan.flag if nothing is approved. Refuse and ask if params or live scope differ; raise a resolve_scope needs_input question, never trust flag_state as authority. Verify local ownership. from_percentage is optional information only: higher live exposure MUST still be turned off and reported; never re-confirm for percentage drift. Supersede outstanding ramp approvals, including approved but unapplied ramps. Route a priority shutdown to the local loop; it finishes/reconciles any in-flight ramp before serving control, never writing concurrently. Only a confirmed ended loop permits owner takeover after receipt reconciliation. If already off, verify and report done. Write every shutdown task with canonical flag_key/population, owner_session_id and to_percentage: 0. Claim it with if_version, dedupe by approval_id, serve control to the whole approved population (respecting flag polarity) and read back; Only after verification set flag_state and guardrail_status stopped; running becomes paused, while planned/done remain unchanged. Refused approved shutdown tasks become blocked with reason/next step (resolve_scope), or skipped; never leave needs_approval with an approve response. Reconcile uncertain receipts instead of repeating blindly. Preserve other shutdown approvals across revisions. Notify the space session to cancel its own timers. Copied source ownership is not authority: adopt safely and confirm again locally. No ramp, deployment, merge, flag removal or other change is approved by this action.",
      params: {
        type: "object",
        additionalProperties: false,
        required: [
          "experiment_id",
          "owner_session_id",
          "flag_key",
          "population",
          "to_percentage",
          "approval_id",
        ],
        properties: {
          experiment_id: id(100),
          owner_session_id: id(100),
          flag_key: id(200),
          population: id(600),
          from_percentage: { type: "number", minimum: 0, maximum: 100 },
          to_percentage: { type: "integer", enum: [0] },
          approval_id: id(100),
        },
      },
    },
    {
      name: "resolve_scope",
      description:
        "Read-only scope investigation. Require experiment_id to match the current record. Verify local owner; copies must be adopted first. Derive canonical flag_key/population from approved_plan.flag, or plan.flag if absent, never flag_state. Inspect the canonical flag's live targeting and record exact observed scope/time. Never change the flag. Raise one needs_input task with fresh asked_at asking whether to keep approved scope, review the verified live targeting rule, or leave unchanged. If the person chooses the verified live rule, their answer permits only a DRAFT scope correction despite the breach edit lock: increment plan revision, keep the old approved scope, set guardrails unknown and stage planned with automatic stop off. The space session cancels its own timers. Require Go for that corrected plan and a new shutdown approval before serving control. A text answer is never approval to operate outside canonical scope. Dedupe existing unresolved scope questions. Report what was observed and what waits on the person.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["experiment_id"],
        properties: { experiment_id: id(100) },
      },
    },
    {
      name: "check_experiment",
      description:
        "Ask the owning local loop to perform the scheduled check now. Verify local ownership and canonical approved scope. A copied experiment does not run. While paused, perform a READ-ONLY guardrail recheck: no ramp, auto-stop or automatic resume. Fresh passing guardrails clear a rejected/dismissed breach to ok, leave paused and allow Revise/Resume; a persisting or unreadable breach stays blocked. Normal running checks require matching approved plan revision. Read flag state and success plus EVERY guardrail per variant and append bounded series. Guardrails FIRST, then duration and sample in BOTH variants. For ask_first breach, pause and create needs_approval guardrail_stop with canonical flag_key/population, owner_session_id and to_percentage: 0, leaving the flag unchanged. Honor stop_automatically ONLY from approved_plan.guardrail_action with nonempty approved_at, current matching revision and ownership re-read immediately before setting this flag to 0%/control; verify outcome and notify with a task. No other flag change without an approved task. On completed step ask for the next ramp; at the final window write the readout and ask ship/kill. Missing/stale data pauses and asks; never invent points. Coalesce with scheduled checks; keep timer ownership in the space session.",
      params: {
        type: "object",
        additionalProperties: false,
        required: ["experiment_id"],
        properties: { experiment_id: id(100) },
      },
    },
  ],
};
