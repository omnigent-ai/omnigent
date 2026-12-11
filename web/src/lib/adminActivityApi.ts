import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

/** One UTC day of the server's active people: counts only. */
export interface ActivePeopleDay {
  day_utc: string;
  weekend: boolean;
  /** Today, still in progress: its counts are so far. */
  today: boolean;
  opened_app: number;
  active: number;
  slack_senders: number;
}

export interface ActivePeople {
  object: "app.active_people";
  today_utc: string;
  since_day_utc: string;
  /** When the server first counted someone opening the app, in Unix seconds. */
  measured_since: number | null;
  days: ActivePeopleDay[];
}

export const activePeopleKey = (days: number) => ["admin-active-people", days] as const;

/** `GET /v1/admin/active-people`: server admins only. */
export async function getActivePeople(days: number, signal?: AbortSignal): Promise<ActivePeople> {
  const res = await authenticatedFetch(`/v1/admin/active-people?days=${days}`, { signal });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ActivePeople;
}

/** The UTC day counting began, e.g. "2026-12-11", or null before anything was counted. */
export function measuredSinceDay(people: ActivePeople): string | null {
  if (people.measured_since === null) return null;
  return new Date(people.measured_since * 1000).toISOString().slice(0, 10);
}

/**
 * The mean of *pick* over the full weekdays after the day counting began (that day only
 * counted part of the time), or null with none yet.
 */
export function weekdayAverage(
  people: ActivePeople,
  pick: (day: ActivePeopleDay) => number,
): number | null {
  const since = measuredSinceDay(people);
  if (since === null) return null;
  const weekdays = people.days.filter((day) => !day.weekend && !day.today && day.day_utc > since);
  if (weekdays.length === 0) return null;
  return weekdays.reduce((sum, day) => sum + pick(day), 0) / weekdays.length;
}
