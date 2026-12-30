import { useState } from "react";
import { ClockIcon, MessageSquareIcon, TicketIcon } from "lucide-react";
import { PageScroll } from "@/components/PageScroll";
import { Button } from "@/components/ui/button";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useDocumentTitle } from "@/lib/documentTitle";
import { newSessionLocation } from "@/lib/newSessionHandoff";
import { absoluteTime, relativeTime } from "@/lib/relativeTime";
import { Link, useNavigate } from "@/lib/routing";
import type { FailureGroup, FailureItem } from "./failures/failureItems";
import { failureReviewPrompt } from "./failures/reviewPrompt";
import { useFailures } from "./failures/useFailures";

const SOURCES = {
  automation: { label: "Automation", icon: ClockIcon },
  session: { label: "Session", icon: MessageSquareIcon },
  ticket: { label: "Ticket", icon: TicketIcon },
};
const GROUP_PREVIEW_SIZE = 5;
const SUMMARY_FORMAT = new Intl.ListFormat("en", { type: "conjunction" });

export function FailuresPage() {
  useDocumentTitle("Failures");
  const navigate = useNavigate();
  const [days, setDays] = useState(1);
  const { groups, counts, isLoading, errors, notes } = useFailures(days);
  const review = (items: FailureItem[]) =>
    navigate(newSessionLocation(failureReviewPrompt(items), []));
  const summary = SUMMARY_FORMAT.format(
    Object.entries(counts).flatMap(([source, count]) =>
      count ? [`${count} ${source}${count === 1 ? "" : "s"}`] : [],
    ),
  );
  return (
    <PageScroll maxWidthClassName="max-w-[960px]" contentClassName="px-4 md:px-10">
      <h1 className="text-2xl font-normal">Failures</h1>
      <p className="mb-4 mt-1 text-muted-foreground">
        What broke or got stuck in your automations, sessions and ticket boards.
      </p>
      <Tabs
        value={String(days)}
        onValueChange={(value) => setDays(value === "7" ? 7 : 1)}
        componentId="failures.window"
        className="mb-4"
      >
        <TabsList variant="pill" aria-label="Failure time window" className="gap-1">
          <TabsTrigger value="1" aria-controls={undefined} className="h-7 mobile-touch-target px-3">
            24 hours
          </TabsTrigger>
          <TabsTrigger value="7" aria-controls={undefined} className="h-7 mobile-touch-target px-3">
            7 days
          </TabsTrigger>
        </TabsList>
      </Tabs>
      {isLoading && (
        <p role="status" className="mb-4 text-ui text-muted-foreground">
          Loading failures…
        </p>
      )}
      {errors.map(({ label, retry }) => (
        <div
          key={label}
          role="alert"
          className="mb-2 flex items-center justify-between gap-2 rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2 text-ui"
        >
          <span>Couldn't load {label}.</span>
          <Button
            variant="outline"
            size="xs"
            onClick={() => retry()}
            componentId="failures.retry"
            className="mobile-touch-target"
          >
            Retry
          </Button>
        </div>
      ))}
      {notes.map((note) => (
        <p key={note} className="mb-2 text-ui text-muted-foreground">
          {note}
        </p>
      ))}
      {groups.length > 0 ? (
        <>
          <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
            <p className="text-ui text-muted-foreground">{summary}</p>
            <Button
              variant="outline"
              size="sm"
              componentId="failures.review_all"
              className="mobile-touch-target"
              onClick={() => review(groups.flatMap((group) => group.items))}
            >
              Review all with an agent
            </Button>
          </div>
          <div className="space-y-3">
            {groups.map((group) => (
              <FailureSection key={group.cause} group={group} review={review} />
            ))}
          </div>
        </>
      ) : !isLoading && errors.length === 0 ? (
        <p className="text-ui text-muted-foreground">
          No failures found in the last {days === 7 ? "7 days" : "24 hours"}.
        </p>
      ) : null}
    </PageScroll>
  );
}

function FailureSection({
  group,
  review,
}: {
  group: FailureGroup;
  review: (items: FailureItem[]) => void;
}) {
  const [showAll, setShowAll] = useState(false);
  const items = showAll ? group.items : group.items.slice(0, GROUP_PREVIEW_SIZE);
  return (
    <section className="rounded-lg border">
      <div className="flex items-start justify-between gap-3 px-3 py-2">
        <div className="min-w-0 break-words">
          <h2 className="font-medium">{group.reason}</h2>
          {group.fix && <p className="text-ui text-muted-foreground">{group.fix}</p>}
        </div>
        <Button
          variant="outline"
          size="xs"
          aria-label={`Review: ${group.reason}`}
          className="mobile-touch-target"
          componentId="failures.review"
          onClick={() => review(group.items)}
        >
          Review
        </Button>
      </div>
      <ul className="divide-y border-t">
        {items.map((item) => (
          <FailureRow key={item.key} item={item} heading={group.reason} />
        ))}
      </ul>
      {items.length < group.items.length && (
        <div className="border-t px-3 py-2">
          <Button
            variant="ghost"
            size="xs"
            className="mobile-touch-target"
            componentId="failures.show_all"
            onClick={() => setShowAll(true)}
          >
            Show all {group.items.length}
          </Button>
        </div>
      )}
    </section>
  );
}

function FailureRow({ item, heading }: { item: FailureItem; heading: string }) {
  const { icon: Icon, label } = SOURCES[item.source];
  const taskPages = isFeatureEnabled(useServerInfo(), "automations_v2");
  // A cause without its own text is headed by the newest item's detail; don't repeat it.
  const detail = item.detail?.trim().toLowerCase() === heading.toLowerCase() ? null : item.detail;
  return (
    <li className="flex items-start gap-2 px-3 py-2 text-ui">
      <span role="img" aria-label={label} className="mt-0.5 text-muted-foreground">
        <Icon aria-hidden className="size-4" />
      </span>
      <div className="min-w-0 flex-1 break-words">
        <Link
          to={item.source === "automation" && !taskPages ? "/tasks" : item.href}
          componentId="failures.open_item"
          className="font-medium hover:underline"
        >
          {item.title}
        </Link>
        <div className="flex flex-wrap gap-x-2 text-muted-foreground">
          {item.context && <span>{item.context}</span>}
          {item.count > 1 && <span>failed {item.count} times</span>}
          {item.status && <span>{item.status}</span>}
        </div>
        {detail && <p className="line-clamp-2 text-muted-foreground">{detail}</p>}
        {item.sessionId && item.source !== "session" && (
          <Link
            to={`/c/${encodeURIComponent(item.sessionId)}`}
            componentId="failures.open_session"
            className="text-muted-foreground underline"
          >
            Open session
          </Link>
        )}
      </div>
      <span title={absoluteTime(item.at * 1000)} className="shrink-0 text-muted-foreground">
        {relativeTime(item.at * 1000)}
      </span>
    </li>
  );
}
