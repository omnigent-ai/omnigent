import { useState, type ComponentPropsWithoutRef } from "react";
import type { UseQueryResult } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { newSessionLocation } from "@/lib/newSessionHandoff";
import { absoluteTime, relativeTime } from "@/lib/relativeTime";
import { Link, useNavigate } from "@/lib/routing";
import type { FailureGroup, FailureItem } from "./failureItems";
import { failureReviewPrompt } from "./reviewPrompt";

const GROUP_PREVIEW_SIZE = 5;

/** What failed, by cause, with a Review button that drafts a session to investigate. */
export function FailureGroups({
  groups,
  summary,
  reads,
  notes,
  empty,
}: {
  groups: FailureGroup[];
  summary: string;
  /** What the list is made from, with what to say if a part can't be loaded. */
  reads: { query: Pick<UseQueryResult, "isLoading" | "isError" | "refetch">; error: string }[];
  notes: string[];
  empty: string;
}) {
  const navigate = useNavigate();
  const isLoading = reads.some(({ query }) => query.isLoading);
  const failed = reads.filter(({ query }) => query.isError);
  const review = (items: FailureItem[]) =>
    navigate(newSessionLocation(failureReviewPrompt(items), []));
  return (
    <>
      {isLoading && (
        <p role="status" className="mb-4 text-ui text-muted-foreground">
          Loading failures…
        </p>
      )}
      {failed.map(({ query, error }) => (
        <div
          key={error}
          role="alert"
          className="mb-2 flex items-center justify-between gap-2 rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2 text-ui"
        >
          <span>{error}</span>
          <FailureButton
            variant="outline"
            onClick={() => void query.refetch()}
            componentId="failures.retry"
          >
            Retry
          </FailureButton>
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
            <FailureButton
              variant="outline"
              size="sm"
              componentId="failures.review_all"
              onClick={() => review(groups.flatMap((group) => group.items))}
            >
              Review all with an agent
            </FailureButton>
          </div>
          <div className="space-y-3">
            {groups.map((group) => (
              <FailureSection key={group.cause} group={group} review={review} />
            ))}
          </div>
        </>
      ) : !isLoading && failed.length === 0 ? (
        <p className="text-ui text-muted-foreground">{empty}</p>
      ) : null}
    </>
  );
}

function FailureButton(props: ComponentPropsWithoutRef<typeof Button>) {
  return <Button size="xs" className="mobile-touch-target" {...props} />;
}

function FailureSection({
  group,
  review,
}: {
  group: FailureGroup;
  review: (items: FailureItem[]) => void;
}) {
  const [showAll, setShowAll] = useState(false);
  const taskPages = isFeatureEnabled(useServerInfo(), "automations_v2");
  const items = showAll ? group.items : group.items.slice(0, GROUP_PREVIEW_SIZE);
  return (
    <section className="rounded-lg border">
      <div className="flex items-start justify-between gap-3 px-3 py-2">
        <div className="min-w-0 break-words">
          <h2 className="font-medium">{group.reason}</h2>
          {group.fix && <p className="text-ui text-muted-foreground">{group.fix}</p>}
        </div>
        <FailureButton
          variant="outline"
          aria-label={`Review: ${group.reason}`}
          componentId="failures.review"
          onClick={() => review(group.items)}
        >
          Review
        </FailureButton>
      </div>
      <ul className="divide-y border-t">
        {items.map((item) => {
          const times =
            group.cause === "waiting" ? `${item.count} sessions` : `failed ${item.count} times`;
          const facts = [item.count > 1 && times, item.status].filter(Boolean).join(" · ");
          // A cause without its own text is headed by the newest item's detail; don't repeat it.
          const detail =
            item.detail?.trim().toLowerCase() === group.reason.toLowerCase() ? null : item.detail;
          return (
            <li key={item.key} className="flex items-start gap-2 px-3 py-2 text-ui">
              <div className="min-w-0 flex-1 break-words">
                <Link
                  to={item.source === "automation" && !taskPages ? "/tasks" : item.href}
                  componentId="failures.open_item"
                  className="font-medium hover:underline"
                >
                  {item.title}
                </Link>
                {facts && <p className="text-muted-foreground">{facts}</p>}
                {detail && <p className="line-clamp-2 text-muted-foreground">{detail}</p>}
                {item.sessionId && (
                  <Link
                    to={`/c/${encodeURIComponent(item.sessionId)}`}
                    componentId="failures.open_session"
                    className="block w-fit text-muted-foreground underline"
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
        })}
      </ul>
      {items.length < group.items.length && (
        <div className="border-t px-3 py-2">
          <FailureButton
            variant="ghost"
            componentId="failures.show_all"
            onClick={() => setShowAll(true)}
          >
            Show all {group.items.length}
          </FailureButton>
        </div>
      )}
    </section>
  );
}
