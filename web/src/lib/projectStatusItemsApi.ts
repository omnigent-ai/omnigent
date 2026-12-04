import { authenticatedFetch } from "./identity";
import type { KpiUnit } from "./projectKpisApi";
import { apiErrorFromResponse } from "./sessionsApi";

/** The metrics a Summary number or KPI tile can drill into. */
export type StatusItemMetric =
  | "merged_prs"
  | "spend_usd"
  | "tickets_shipped"
  | "rework_tickets"
  | "time_to_merged_median_hours"
  | "time_to_merged_p90_hours"
  | "changes_landed"
  | "daily_active_humans"
  | "spend_per_finished_ticket_usd"
  | "tickets_submitted";

/** 7d / 30d / all as on the Summary, or `trend`: the KPI tiles' 7 full days plus today. */
export type StatusItemRange = "7d" | "30d" | "all" | "trend";

export interface ProjectStatusItem {
  day_utc: string | null;
  at: number | null;
  kind: "ticket" | "pull_request" | "session" | "person";
  /** Ticket ID, PR URL or root session ID. */
  id: string;
  title: string | null;
  url: string | null;
  member: string | null;
  /** Hours for time metrics, USD for spend, else null. */
  value: number | null;
  detail?: {
    from_stage_id?: string;
    to_stage_id?: string;
    /** A landed change's or merged PR's size, generated files left out for landed ones. */
    added?: number;
    removed?: number;
    raw_added?: number;
    raw_removed?: number;
  } | null;
  /** False when the total counts it on a later day instead. */
  counted_in_total: boolean;
  reason?: string | null;
}

/** "over 5 weekdays, 11-24 to 11-28": the days a daily-active-people total averaged. */
export function averagedWeekdaysText(items: ProjectStatusItems): string {
  const count = items.sample_size ?? 0;
  const span =
    items.averaged_from_day_utc && items.averaged_to_day_utc
      ? items.averaged_from_day_utc === items.averaged_to_day_utc
        ? `, ${items.averaged_from_day_utc.slice(5)}`
        : `, ${items.averaged_from_day_utc.slice(5)} to ${items.averaged_to_day_utc.slice(5)}`
      : "";
  return ` over ${count} ${count === 1 ? "weekday" : "weekdays"}${span}`;
}

export interface ProjectStatusItems {
  object: "project.status_items";
  project_id: string;
  metric: StatusItemMetric;
  unit: KpiUnit;
  range: StatusItemRange;
  member: string | null;
  since_day_utc: string | null;
  today_utc: string;
  available: boolean;
  total: number | null;
  sample_size: number | null;
  /** Daily active people: the first and last UTC day averaged (today waits until it ends). */
  averaged_from_day_utc?: string | null;
  averaged_to_day_utc?: string | null;
  days: { day_utc: string; value: number | null; items: number }[];
  items: ProjectStatusItem[];
  excluded: ProjectStatusItem[];
  truncated: boolean;
  /** Rows about other people withheld from this viewer; the numbers still count them. */
  hidden_items?: number;
}

export interface StatusItemsQuery {
  metric: StatusItemMetric;
  range: StatusItemRange;
  member?: string | null;
}

export function projectStatusItemsKey(projectId: string, query: StatusItemsQuery) {
  return ["project-status-items", projectId, query.metric, query.range, query.member ?? null];
}

export async function getProjectStatusItems(
  projectId: string,
  query: StatusItemsQuery,
  signal?: AbortSignal,
): Promise<ProjectStatusItems> {
  const params = new URLSearchParams({ metric: query.metric, range: query.range });
  if (query.member) params.set("member", query.member);
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(projectId)}/status/items?${params}`,
    { signal },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectStatusItems;
}
