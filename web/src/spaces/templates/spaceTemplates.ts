// Starting points for a new space, each a working example of the SDK's patterns. A template's
// revision is published as the space's first version.

import { DATA_STORY_REVISION } from "./dataStoryTemplate";
import { FEEDBACK_MINER_REVISION } from "./feedbackMinerTemplate";
import type { CreateSpaceRevisionRequest } from "../api/spaceApi";
import { HILL_CLIMBER_REVISION } from "./hillClimberTemplate";
import { WHERE_WAS_I_REVISION } from "./whereWasITemplate";

export type SpaceTemplateId =
  "where-was-i" | "data-story" | "hill-climber" | "feedback-miner" | "blank";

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
  minerName: "Feedback miner",
  minerDescription:
    "Reads the feedback sources you name on a schedule, groups the feedback into themes, and tracks each theme's count over time.",
  minerShowsSources:
    "A check before any work: each named source is readable through the tools connected here, with a sample read",
  minerShowsThemes:
    "Themes with their counts over time, rising or falling, and short paraphrased examples with source references",
  minerShowsPromote:
    "Promote a theme into a spec pull request, or a ready-to-use Hill climber target you paste yourself",
  minerShowsWaiting: "What waits on you: the plan's go, which themes to promote, and merges",
  minerSuggestScan: "Find feedback-worthy areas in my sessions from the last 2 weeks",
  minerSuggestOwn: "Mine feedback about the reports feature weekly",
  minerSuggestCadence: "Run the pass every Monday morning",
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
    id: "feedback-miner",
    name: messages.minerName,
    description: messages.minerDescription,
    shows: [
      messages.minerShowsSources,
      messages.minerShowsThemes,
      messages.minerShowsPromote,
      messages.minerShowsWaiting,
    ],
    suggestions: [
      messages.minerSuggestScan,
      messages.minerSuggestOwn,
      messages.minerSuggestCadence,
    ],
    revision: FEEDBACK_MINER_REVISION,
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
