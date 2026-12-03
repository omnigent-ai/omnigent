// Starting points for a new space, each a working example of the SDK's patterns. A template's
// revision is published as the space's first version.

import { BUG_BURNDOWN_REVISION } from "./bugBurndownTemplate";
import { DATA_STORY_REVISION } from "./dataStoryTemplate";
import type { CreateSpaceRevisionRequest } from "../api/spaceApi";
import { HILL_CLIMBER_REVISION } from "./hillClimberTemplate";
import { AB_TESTER_REVISION } from "./abTesterTemplate";
import { KPI_KEEPER_REVISION } from "./kpiKeeperTemplate";
import { WHERE_WAS_I_REVISION } from "./whereWasITemplate";

export type SpaceTemplateId =
  | "where-was-i"
  | "data-story"
  | "hill-climber"
  | "bug-burndown"
  | "kpi-keeper"
  | "ab-tester"
  | "blank";

export interface SpaceTemplate {
  id: SpaceTemplateId;
  name: string;
  description: string;
  /** What the template shows off, for its preview. */
  shows: string[];
  /** First requests offered in its space session. */
  suggestions: string[];
  /** Null for a blank space, which its session builds from scratch. */
  revision: CreateSpaceRevisionRequest | null;
}

// Shown in the New space dialog and the template preview.
const messages = {
  radarName: "Where was I?",
  radarDescription: "Tracks every change you have in flight, from commit to impact report.",
  radarShowsSummary:
    "Each change from your recent sessions on its track: before the PR, in review, rolling out, or waiting on metrics",
  radarShowsDesign:
    "What waits on what, the PRs and flags involved, and the sessions working on each change",
  radarShowsSteps:
    "Only the next step you are sure to want, such as ramping a flag after two quiet days; it learns how each project ships from what you click",
  radarShowsRescan:
    "A page your space session designs for your work, and a daily rescan from its menu",
  radarSuggestScan: "Scan my sessions from the last 3 days",
  radarSuggestLanes: "Show my changes as a board by stage",
  radarSuggestWindow: "We don't use flags in the web app: we canary, then roll out",
  storyName: "Data story",
  storyDescription:
    "Finds the stories in your recent data work, then builds the one you pick from real data.",
  storyShowsIdeas:
    "Story ideas from your recent sessions: the tables you queried and the metrics you checked",
  storyShowsBuild:
    "The story you pick, built from real data: a headline number, annotated charts, the takeaways",
  storyShowsDesign: "A page your space session designs for that story, so no two look alike",
  storyShowsRefresh:
    "Refresh data, a weekly refresh from its menu, and where every number comes from",
  storySuggestFind: "Find stories in my sessions from the last 7 days",
  storySuggestOwn: "Build a story about my team's weekly active users",
  storySuggestWindow: "Look back 30 days for story ideas",
  climbName: "Hill climber",
  climbDescription:
    "Picks a metric worth improving, checks that it can be measured, then climbs it with experiments you approve.",
  climbShowsTargets: "Targets worth climbing from your recent sessions, or one you name",
  climbShowsCheck:
    "A check before any work: one clear metric, and whether a change can be measured locally, in staging or only in production",
  climbShowsPlan: "A plan to review: send feedback, or say go",
  climbShowsClimb:
    "The climb as it runs: the best and latest results against the baseline and target, the hypotheses, the tasks, and what waits on you",
  climbSuggestScan: "Find targets in my sessions from the last 2 weeks",
  climbSuggestOwn: "Climb the wall time of our test suite",
  climbSuggestLocal: "Keep experiments local: nothing in staging or production",
  bugName: "Bug burndown",
  bugDescription:
    "Reproduce issues from a chosen query, fix them with regression tests, and bring each PR to merge-ready.",
  bugShowsQueries: "Issue queries suggested from recent sessions or named by you",
  bugShowsCheck: "A read-only check of tracker access, repository, test command and sample issue",
  bugShowsPlan: "A plan for priorities, parallel work, daily checks and behavior changes",
  bugShowsWork:
    "Issue progress and decisions waiting on you, including behavior changes and merges",
  bugSuggestFind: "Find bug queues from my recent sessions",
  bugSuggestQuery: "Work on bugs with a label in my repository",
  bugSuggestDaily: "Check for new issues daily",
  kpiName: "KPI keeper",
  kpiDescription:
    "Watches one SLO or KPI on a schedule, ties each change to deploys, flags or traffic, and investigates the ones you pick.",
  kpiShowsSuggestions: "KPIs worth watching from your recent sessions, or one you name",
  kpiShowsCheck:
    "A workability check before any work: whether the metric can be read, and whether deploy, feature-flag and traffic history can too",
  kpiShowsPlan:
    "A plan to review: cadence, the objective and its normal band, the detection rule and the correlation window",
  kpiShowsWatch:
    "The watch as it runs: readings against the objective, each change with its candidate causes, and what waits on you",
  kpiSuggestScan: "Find KPIs to watch in my sessions from the last 2 weeks",
  kpiSuggestOwn: "Watch checkout availability against its 99.9% objective",
  kpiSuggestCadence: "Check once a day and only investigate what I approve",
  abTesterName: "A/B tester",
  abTesterDescription:
    "Runs an A/B test behind a feature flag, checks daily metrics and guardrails, and asks before each ramp.",
  abTesterShowsChange:
    "A change from recent sessions or one you name, with read-only flag, metric and sample-size checks",
  abTesterShowsPlan:
    "A plan with variants, success and guardrail metrics, ramp steps and a clear guardrail stop setting",
  abTesterShowsRunning: "Daily per-variant charts, ramp-step history, tasks and what waits on you",
  abTesterShowsReadout:
    "A readout with uncertainty and a recommendation; shipping or killing still needs approval",
  abTesterSuggestScan: "Find a change in my recent sessions that needs a production A/B test",
  abTesterSuggestOwn: "Test compact search results behind a feature flag",
  abTesterSuggestGuardrails:
    "Ask me first when a guardrail breaks; ask me before every flag change",
  blankName: "Blank",
  blankDescription: "An empty space. Describe what it should do in its session.",
  blankShows: "Nothing yet: its session builds it with you",
} as const;

export const SPACE_TEMPLATES: readonly SpaceTemplate[] = [
  {
    id: "where-was-i",
    name: messages.radarName,
    description: messages.radarDescription,
    shows: [
      messages.radarShowsSummary,
      messages.radarShowsDesign,
      messages.radarShowsSteps,
      messages.radarShowsRescan,
    ],
    suggestions: [
      messages.radarSuggestScan,
      messages.radarSuggestLanes,
      messages.radarSuggestWindow,
    ],
    revision: WHERE_WAS_I_REVISION,
  },
  {
    id: "data-story",
    name: messages.storyName,
    description: messages.storyDescription,
    shows: [
      messages.storyShowsIdeas,
      messages.storyShowsBuild,
      messages.storyShowsDesign,
      messages.storyShowsRefresh,
    ],
    suggestions: [messages.storySuggestFind, messages.storySuggestOwn, messages.storySuggestWindow],
    revision: DATA_STORY_REVISION,
  },
  {
    id: "hill-climber",
    name: messages.climbName,
    description: messages.climbDescription,
    shows: [
      messages.climbShowsTargets,
      messages.climbShowsCheck,
      messages.climbShowsPlan,
      messages.climbShowsClimb,
    ],
    suggestions: [messages.climbSuggestScan, messages.climbSuggestOwn, messages.climbSuggestLocal],
    revision: HILL_CLIMBER_REVISION,
  },
  {
    id: "bug-burndown",
    name: messages.bugName,
    description: messages.bugDescription,
    shows: [
      messages.bugShowsQueries,
      messages.bugShowsCheck,
      messages.bugShowsPlan,
      messages.bugShowsWork,
    ],
    suggestions: [messages.bugSuggestFind, messages.bugSuggestQuery, messages.bugSuggestDaily],
    revision: BUG_BURNDOWN_REVISION,
  },
  {
    id: "kpi-keeper",
    name: messages.kpiName,
    description: messages.kpiDescription,
    shows: [
      messages.kpiShowsSuggestions,
      messages.kpiShowsCheck,
      messages.kpiShowsPlan,
      messages.kpiShowsWatch,
    ],
    suggestions: [messages.kpiSuggestScan, messages.kpiSuggestOwn, messages.kpiSuggestCadence],
    revision: KPI_KEEPER_REVISION,
  },
  {
    id: "ab-tester",
    name: messages.abTesterName,
    description: messages.abTesterDescription,
    shows: [
      messages.abTesterShowsChange,
      messages.abTesterShowsPlan,
      messages.abTesterShowsRunning,
      messages.abTesterShowsReadout,
    ],
    suggestions: [
      messages.abTesterSuggestScan,
      messages.abTesterSuggestOwn,
      messages.abTesterSuggestGuardrails,
    ],
    revision: AB_TESTER_REVISION,
  },
  {
    id: "blank",
    name: messages.blankName,
    description: messages.blankDescription,
    shows: [messages.blankShows],
    suggestions: [],
    revision: null,
  },
];

export function spaceTemplate(id: string | null | undefined): SpaceTemplate | undefined {
  return SPACE_TEMPLATES.find((template) => template.id === id);
}

// Spaces this tab just created from a template, so their session pane offers its first requests.
const startedFromTemplate = new Map<string, SpaceTemplateId>();

export function rememberSpaceTemplate(appId: string, templateId: SpaceTemplateId): void {
  startedFromTemplate.set(appId, templateId);
}

export function templateForSpace(appId: string | undefined): SpaceTemplate | undefined {
  return appId === undefined ? undefined : spaceTemplate(startedFromTemplate.get(appId));
}
