import { useQuery } from "@tanstack/react-query";
import { PageScroll } from "@/components/PageScroll";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import {
  type ActivePeople,
  activePeopleKey,
  getActivePeople,
  measuredSinceDay,
  weekdayAverage,
} from "@/lib/adminActivityApi";

const DAYS = 30;
const AVERAGE = new Intl.NumberFormat("en-US", { maximumFractionDigits: 1 });
const WEEKDAY = new Intl.DateTimeFormat("en-US", { weekday: "short", timeZone: "UTC" });

function weekdayName(dayUtc: string): string {
  return WEEKDAY.format(new Date(`${dayUtc}T00:00:00Z`));
}

/** Server admins' daily count of the people using the app, across every project and session. */
export function AdminActivityPage() {
  const isAdmin = useIsAdmin();
  const people = useQuery({
    queryKey: activePeopleKey(DAYS),
    queryFn: ({ signal }) => getActivePeople(DAYS, signal),
    enabled: isAdmin,
  });
  return (
    <PageScroll maxWidthClassName="max-w-4xl" contentClassName="px-4 md:px-8" extraBottom="2.5rem">
      <h1 className="text-2xl font-medium">Active people</h1>
      <p className="mt-1 mb-6 text-sm text-muted-foreground">
        People using this server each UTC day, across every project and personal session. Counts
        only; agents never count.
      </p>
      {!isAdmin ? (
        <p className="text-ui text-muted-foreground">Only server admins can see active people.</p>
      ) : people.error ? (
        <div
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-ui text-destructive"
        >
          {people.error.message}
        </div>
      ) : people.data ? (
        <ActivePeopleTable people={people.data} />
      ) : (
        <p className="text-ui text-muted-foreground">Loading...</p>
      )}
    </PageScroll>
  );
}

function ActivePeopleTable({ people }: { people: ActivePeople }) {
  const since = measuredSinceDay(people);
  const opened = weekdayAverage(people, (day) => day.opened_app);
  const active = weekdayAverage(people, (day) => day.active);
  const rows = [...people.days].reverse();
  return (
    <div data-testid="admin-active-people">
      <p className="mb-4 text-ui">
        {since === null
          ? "Nothing counted yet: counting starts once people use this version of the server."
          : opened === null || active === null
            ? `Counting since ${since} (UTC). Weekday averages appear after the first full weekday.`
            : `Weekday average since ${since}: ${AVERAGE.format(opened)} opened the app, ${AVERAGE.format(active)} did something.`}
      </p>
      <div className="overflow-hidden rounded-md border border-border">
        <table className="w-full text-ui">
          <thead className="bg-muted/40 text-left text-sm uppercase text-muted-foreground">
            <tr>
              <th className="px-3 py-2 font-medium">Day (UTC)</th>
              <th className="px-3 py-2 text-right font-medium">Opened the app</th>
              <th className="px-3 py-2 text-right font-medium">Did something</th>
              <th className="px-3 py-2 text-right font-medium">Slack senders</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((day) => (
              <tr
                key={day.day_utc}
                className={
                  day.weekend
                    ? "border-t border-border text-muted-foreground"
                    : "border-t border-border"
                }
                data-testid="admin-active-people-day"
              >
                <td className="px-3 py-2">
                  {weekdayName(day.day_utc)} {day.day_utc}
                  {day.today ? " (today so far)" : ""}
                </td>
                <td className="px-3 py-2 text-right tabular-nums">{day.opened_app}</td>
                <td className="px-3 py-2 text-right tabular-nums">{day.active}</td>
                <td className="px-3 py-2 text-right tabular-nums">{day.slack_senders}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mt-3 text-sm text-muted-foreground">
        Weekends are dimmed. "Did something" means sent a message, typed in a terminal, answered a
        prompt, or filed, edited or commented on a ticket. Slack senders aren't matched to people,
        so they're counted separately.
      </p>
    </div>
  );
}
