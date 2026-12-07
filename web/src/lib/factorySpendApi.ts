// Bounded snapshot reads; rebuilding is always an explicit Editor action.
import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";
import type { ProjectIdentity } from "./factoryApi";

export type SpendDimension = "role" | "ticket";
export interface SpendAttributionPage {
  generation: string;
  first_day: number;
  last_day: number;
  as_of: number;
  building: boolean;
  total_micros: number;
  unattributed_role_micros: number;
  unattributed_ticket_micros: number;
  partial: boolean;
  skipped: number;
  skipped_by_source: Record<string, number>;
  approximate: boolean;
  approximation_reasons: string[];
  limitations: string;
  page_skipped: number;
  totals_scope: "generation";
  items: { identity_id?: string; ticket_id?: string; micros: number }[];
  next_cursor: string | null;
}
export interface SpendBuild {
  complete: boolean;
  building: boolean;
  generation: string | null;
  progress: { phase: string; sources_read: number } | null;
}

const root = (projectId: string) => ["factory", projectId, "spend-breakdown"] as const;
export const spendKeys = {
  root,
  heads: (projectId: string, days: number) => [...root(projectId), "head", days] as const,
  head: (projectId: string, days: number, dimension: SpendDimension) =>
    [...spendKeys.heads(projectId, days), dimension] as const,
  pages: (projectId: string, days: number, dimension: SpendDimension, generation: string) =>
    [...root(projectId), "pages", days, dimension, generation] as const,
  names: (projectId: string) => [...root(projectId), "role-names"] as const,
  build: (projectId: string, days: number) => [...root(projectId), "build", days] as const,
  refusal: (projectId: string) => [...root(projectId), "refusal"] as const,
};

async function request<T>(path: string, signal?: AbortSignal, method = "GET"): Promise<T> {
  const response = await authenticatedFetch(path, { signal, method });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return response.json();
}
const path = (projectId: string) => `/v1/projects/${encodeURIComponent(projectId)}`;

export function getSpendAttribution(
  projectId: string,
  days: number,
  dimension: SpendDimension,
  after: string | null,
  signal?: AbortSignal,
): Promise<SpendAttributionPage> {
  const query = new URLSearchParams({ dimension, days: String(days), limit: "50" });
  if (after !== null) query.set("after", after);
  return request(`${path(projectId)}/factory/beta/spend/attribution?${query}`, signal);
}
export function buildSpendAttribution(projectId: string, days: number): Promise<SpendBuild> {
  return request(
    `${path(projectId)}/factory/beta/kpis/attribution/refresh?days=${days}`,
    undefined,
    "POST",
  );
}
export function getSpendRoleNames(projectId: string, signal?: AbortSignal) {
  return request<{
    data: Pick<ProjectIdentity, "id" | "name" | "retired">[];
    next_cursor: string | null;
  }>(`${path(projectId)}/identities?limit=100`, signal);
}
