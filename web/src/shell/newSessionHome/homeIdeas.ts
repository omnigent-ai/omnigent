import type { ComponentType } from "react";
import { AppWindow, Cloud, FileText, Gauge, Headset, PencilLine, ScrollText } from "lucide-react";
import {
  GitHubIcon,
  JiraIcon,
  LinearIcon,
  PagerDutyIcon,
  SlackIcon,
} from "@/components/icons/IntegrationIcons";

export interface HomeIdea {
  title: string;
  description: string;
  prompt: string;
  icons: ComponentType<{ size: number; strokeWidth: number }>[];
  placement?: string;
  emphasized?: boolean;
}

const grid = {
  rows: "@min-[680px]:auto-rows-[minmax(176px,auto)]",
  columns: "@min-[680px]:grid-cols-4",
};

const hero = {
  placement: "@min-[680px]:col-span-2 @min-[680px]:row-span-2",
  emphasized: true,
};

export const HOME_IDEA_SECTIONS: {
  id: string;
  title: string;
  rows: string;
  columns: string;
  cards: HomeIdea[];
}[] = [
  {
    id: "build-migrate",
    title: "Build & Migrate",
    ...grid,
    cards: [
      {
        ...hero,
        title: "Codebase migration",
        description:
          "Walk a dependency graph, migrate targets in parallel worktrees, verify builds, and open reviewable PRs.",
        prompt:
          "Build a factory that migrates a codebase from an old framework, API, or build target to a new one. Have an orchestrator build a dependency graph and spawn parallel workers in isolated worktrees once upstream targets are green. Run the build and test suite with bounded retries, then open small reviewable PRs for human merge. Ask me for the repo, source and target patterns, and validation commands.",
        icons: [GitHubIcon, LinearIcon, JiraIcon],
      },
      {
        title: "Ticket-to-PR delivery line",
        description:
          "Claim scoped tickets or specs, split them into slices, build and test stacked PRs, and pause for approval.",
        prompt:
          "Build a factory that watches a Jira or Linear queue for labeled tickets and splits each one into small dependency-ordered slices. Assign isolated workers to write the spec, implementation, and tests for each slice. Gate every slice on green CI and an independent review pass before opening stacked draft PRs for human approval. Ask me for the tracker filter, repo, and team rules.",
        icons: [LinearIcon, JiraIcon, GitHubIcon, SlackIcon],
      },
      {
        title: "Flag and tech-debt cleanup",
        description:
          "Sweep rolled-out feature flags, unused code, and stale TODOs on a schedule and ship verified cleanup PRs.",
        prompt:
          "Build a factory that runs on a schedule to find fully rolled-out feature flags, unused code paths, and stale TODOs tied to closed tickets. Verify each flag is 100% live or dead before spawning a worker to remove it. Run the test suite and open one small cleanup PR per item for owner approval. Ask me for the repo, flag system, and rollout threshold.",
        icons: [GitHubIcon, LinearIcon, JiraIcon],
      },
      {
        title: "Automated UI bug bash",
        description:
          "Send browser agents across staging to catch broken flows and UX bugs, capture screenshots, and open fix PRs.",
        prompt:
          "Build a factory that runs browser agents against a staging URL on a schedule or after major merges. Have workers test key user journeys, layout, and accessibility across desktop and mobile. For every broken flow or visual bug it reproduces, capture screenshots and console logs, file a ticket, and open a draft fix PR with before-and-after proof. Ask me for the staging URL, repo, and priority flows.",
        icons: [AppWindow, LinearIcon, JiraIcon, GitHubIcon],
      },
      {
        title: "Docs freshness factory",
        description:
          "Audit docs against merged PRs and code claims weekly, fix drift, and open verified doc PRs.",
        prompt:
          "Build a factory that audits documentation weekly against recently merged PRs, code comments, and user feedback from Slack or tickets. Flag drifted pages or contradicting claims, verify code examples against the default branch, and open small ready-to-review doc PRs that follow our style guide. Ask me for the docs repo, source repos, and feedback channels.",
        icons: [GitHubIcon, SlackIcon, FileText],
      },
    ],
  },
  {
    id: "reliability-ops",
    title: "Reliability & Ops",
    ...grid,
    cards: [
      {
        ...hero,
        title: "On-call alert investigator",
        description:
          "Triage incoming PagerDuty and Slack pages, correlate logs and past incidents, post root causes, and open draft fixes.",
        prompt:
          "Build a factory that triggers whenever a PagerDuty alert or incident channel message fires and groups related alerts into one case. Run parallel read-only investigators across logs, metrics, recent deploys, and past incidents. Post an evidence-backed root cause in the alert thread, open a draft fix PR for confirmed code bugs, and save lessons to memory after resolution. Ask me for the PagerDuty service, alert channel, and repos.",
        icons: [PagerDutyIcon, SlackIcon, GitHubIcon],
      },
      {
        title: "Nightly reliability sweep",
        description:
          "Scan prod error logs and past postmortems nightly, prove each bug with a failing test, and open fix PRs.",
        prompt:
          "Build a factory that sweeps production error logs, SLI dips, and open postmortem patterns every night to find recurring bugs. Rank issues by customer impact, prove each bug with a failing regression test, and open a minimal fix PR once CI passes. Track merged and closed outcomes to improve future runs. Ask me for the log source, repos, and severity bar.",
        icons: [GitHubIcon, ScrollText, LinearIcon, JiraIcon],
      },
      {
        title: "Support escalation factory",
        description:
          "Investigate customer escalations across logs and threads, queue verified replies, and open fix PRs for product bugs.",
        prompt:
          "Build a factory that watches incoming customer escalations and support tickets, gathers linked logs, Slack threads, and recent releases, and runs a root-cause investigation. Queue a verified customer reply and internal brief for human approval before sending, and open a draft bug-fix PR whenever the root cause is a product defect. Ask me for the support queue, escalation channel, and repos.",
        icons: [Headset, SlackIcon, GitHubIcon],
      },
      {
        title: "Release rollout monitor",
        description:
          "Watch builds, canaries, and staged rollouts continuously, bisect regressions, and open fix or revert PRs.",
        prompt:
          "Build a factory that runs a persistent watcher over builds, release pipelines, canaries, and staged rollouts. When a build breaks or canary metrics regress, cluster failures, bisect the culprit commit, and open a draft fix or revert PR. Ask the release owner before promoting or rolling back. Ask me for the release pipeline, health checks, and notification channel.",
        icons: [GitHubIcon, SlackIcon, PagerDutyIcon],
      },
      {
        title: "Security remediation factory",
        description:
          "Prioritize reported security defects and policy violations, test patches in sandboxes, and drive fixes to merge.",
        prompt:
          "Build a factory that pulls open security findings, container vulnerability reports, and policy violations on a schedule and prioritizes them by reported severity. For each confirmed issue, spin up an isolated sandbox to build and test the patch or config fix, open an owner-review PR, and track remediation to zero. Ask me for the security feed, repos, and policy rules.",
        icons: [GitHubIcon, LinearIcon, JiraIcon],
      },
    ],
  },
  {
    id: "performance-quality",
    title: "Performance & Quality",
    ...grid,
    cards: [
      {
        ...hero,
        title: "Performance hill-climber",
        description:
          "Pull hot paths from prod profiles, race candidates across models against benchmarks, and open PRs only for proven gains.",
        prompt:
          "Build a factory that reads production CPU, memory, or latency profiles on a schedule and fans out competing optimization attempts across multiple models in isolated sandboxes. Score every candidate against a reproducible baseline benchmark, check memory so failed ideas are not retried, and open PRs only for verified gains. Ask me for the service repo, profiling source, and benchmark command.",
        icons: [GitHubIcon, Gauge],
      },
      {
        title: "CI speedup factory",
        description:
          "Rank slow test targets and broad build graphs from CI data and open PRs only for proven speedups that keep coverage.",
        prompt:
          "Build a factory that ranks our slowest test targets and overly broad build dependencies from CI telemetry every week. Assign a worker per target to trim unnecessary dependencies or speed up slow tests. Verify that test coverage stays intact and runtime drops by a clear threshold before opening one measured PR per win. Ask me for the repo, CI data source, and target threshold.",
        icons: [GitHubIcon],
      },
      {
        title: "Flaky test fixer",
        description:
          "Claim failing or flaky CI tests from a queue, reproduce the root cause in a sandbox, and open verified fix PRs.",
        prompt:
          "Build a factory that pulls failing and flaky CI tests from a priority queue and assigns parallel workers to each target. Have each worker reproduce the flake reliably in an isolated sandbox and fix the root cause without weakening assertions. Verify the fix across repeated runs before opening a PR for human merge. Ask me for the repo, CI flake feed, and rerun count.",
        icons: [GitHubIcon],
      },
      {
        title: "Cloud and telemetry cost cutter",
        description:
          "Spot idle clusters, oversized jobs, and noisy logs, open right-sizing PRs, and verify realized billing savings.",
        prompt:
          "Build a factory that scans cloud billing, cluster usage, and high-volume logs or metrics on a schedule to find idle resources and oversized workloads. Estimate savings, open right-sizing or cleanup PRs for owning teams to approve, and verify realized billing reductions after deploy. Ask me for the billing tables or cloud account, repos, and minimum savings threshold.",
        icons: [GitHubIcon, SlackIcon, Cloud],
      },
      {
        title: "Agent eval optimizer",
        description:
          "Score your AI agents against live traces and eval suites, test prompt or tool fixes, and open PRs that raise pass rates.",
        prompt:
          "Build a factory that runs our AI agent eval suite after merges and on a weekly schedule, grading outputs against production traces and ground-truth checks. Cluster failure modes, test targeted prompt, skill, or tool fixes in isolated runs, and open a draft PR only when eval pass rates improve without regressions. Ask me for the agent repo, eval command, and trace source.",
        icons: [GitHubIcon],
      },
    ],
  },
];

/** Custom: a project the person describes in the composer, under a name they can change. */
export const CUSTOM_HOME_IDEA = {
  title: "Custom",
  description: "Start from an empty prompt and describe what your factory should do.",
  defaultName: "My project",
  icons: [PencilLine],
};
