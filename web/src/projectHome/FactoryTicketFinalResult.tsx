// Final results stay separate from asks, drafts and activity delivery state.
import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { factoryKeys, type FactoryStage, type Ticket } from "@/lib/factoryApi";
import {
  getTicketFinalResult,
  normalizedResultStages,
  resultSettingsFingerprint,
  ticketFinalResultKey,
  type TicketFinalResult,
} from "@/lib/factoryTicketResults";
import { QUERY_RETRY_AFTER_MAX_MS, isRetryableRequestError } from "@/lib/queryRetry";
import { absoluteTime } from "@/lib/relativeTime";
import { ApiError } from "@/lib/sessionsApi";
import { TicketMarkdown } from "./FactoryTicketMarkdown";
import { useSessionReadable } from "./FactoryTicketRoles";

const MAX_TIMER_MS = 2 ** 31 - 1;

export function FactoryTicketFinalResult({
  projectId,
  ticket,
  stages,
  active,
  updating,
  fallbackSessionId,
}: {
  projectId: string;
  ticket: Pick<Ticket, "id" | "stage_id" | "last_position">;
  stages: readonly FactoryStage[];
  active: boolean;
  updating: boolean;
  fallbackSessionId: string | null;
}) {
  const client = useQueryClient();
  const settings = normalizedResultStages(stages);
  const [digest, setDigest] = useState<{ settings: string; value: string | null } | null>(null);
  const [attempt, retryDigest] = useState(0);
  useEffect(() => {
    let current = true;
    void resultSettingsFingerprint(settings).then(
      (value) => {
        if (current) setDigest({ settings, value });
      },
      () => {
        if (current) setDigest({ settings, value: null });
      },
    );
    return () => {
      current = false;
    };
  }, [settings, attempt]);
  const fingerprint = digest?.settings === settings ? digest.value : null;
  const digestPending = digest?.settings !== settings;
  const prefix = ticketFinalResultKey(projectId, ticket.id);
  const query = useQuery<TicketFinalResult | null>({
    queryKey: [...prefix, ticket.stage_id, ticket.last_position, fingerprint],
    queryFn: async ({ signal }) => {
      try {
        return await getTicketFinalResult(projectId, ticket.id, signal);
      } catch (error) {
        if (
          !signal.aborted &&
          error instanceof ApiError &&
          [401, 403, 404].includes(error.status)
        ) {
          // A missing route and a permission refusal can both be 404. Erase old
          // results and let the ordinary ticket read confirm continued access.
          client.setQueriesData({ queryKey: prefix }, () => null);
          void client.invalidateQueries({
            queryKey: factoryKeys.ticket(projectId, ticket.id),
            exact: true,
          });
        }
        throw error;
      }
    },
    enabled: active && fingerprint !== null,
    retry: false,
  });
  useEffect(
    () => () => {
      const queryKey = ticketFinalResultKey(projectId, ticket.id);
      void client.cancelQueries({ queryKey });
      client.removeQueries({ queryKey });
    },
    [client, projectId, ticket.id],
  );

  const retryAt =
    query.error instanceof ApiError
      ? query.errorUpdatedAt + Math.min(query.error.retryAfterMs ?? 0, QUERY_RETRY_AFTER_MAX_MS)
      : 0;
  const [, tick] = useState(0);
  useEffect(() => {
    if (retryAt <= Date.now()) return;
    let timer = setTimeout(
      function recheckRetryWindow() {
        const remaining = retryAt - Date.now();
        if (remaining > 0) {
          // Timers can wake before the wall clock reaches the retry deadline.
          timer = setTimeout(recheckRetryWindow, Math.min(MAX_TIMER_MS, Math.max(5, remaining)));
        } else {
          tick((value) => value + 1);
        }
      },
      Math.min(MAX_TIMER_MS, retryAt - Date.now()),
    );
    return () => clearTimeout(timer);
  }, [retryAt]);

  const ahead =
    query.data !== null &&
    query.data !== undefined &&
    fingerprint !== null &&
    query.data.stage_settings_fingerprint === fingerprint &&
    query.data.last_position > ticket.last_position;
  useEffect(() => {
    if (ahead)
      void client.invalidateQueries({
        queryKey: factoryKeys.ticket(projectId, ticket.id),
        exact: true,
      });
  }, [ahead, client, projectId, ticket.id, ticket.last_position]);

  if (!active) return null;
  if (query.error instanceof ApiError && [401, 403, 404].includes(query.error.status)) return null;
  const data = query.data;
  const matches =
    data?.stage_id === ticket.stage_id &&
    data.last_position === ticket.last_position &&
    fingerprint !== null &&
    data.stage_settings_fingerprint === fingerprint;
  if (matches && data.state === "not_completed") return null;
  const pending =
    updating || digestPending || (fingerprint !== null && (query.isFetching || query.isPending));
  const present =
    !pending && !query.isError && matches && data.state === "present" ? data.result : null;
  return (
    <section
      aria-label="Final update"
      className="space-y-2 rounded-lg border border-border/60 bg-muted/30 px-3 py-2.5"
    >
      <h3 className="flex items-baseline justify-between gap-3 text-sm font-medium">
        Final update
        {present && (
          <time
            className="text-xs font-normal text-muted-foreground"
            dateTime={new Date(present.created_at * 1000).toISOString()}
          >
            {absoluteTime(present.created_at * 1000)}
          </time>
        )}
      </h3>
      {pending ? (
        <Spinner className="size-4" aria-label="Loading final update" />
      ) : present ? (
        <FinalResultMarkdown
          projectId={projectId}
          result={present}
          fallbackSessionId={fallbackSessionId}
        />
      ) : !query.isError && matches && data.state === "absent" ? (
        <p className="text-sm text-muted-foreground">
          No final update has been posted for this completion.
        </p>
      ) : (
        <div className="space-y-2">
          <p className="text-sm text-muted-foreground">
            {query.isError && isRetryableRequestError(query.error)
              ? "Final update temporarily unavailable. Try again."
              : "Final update unavailable. Check ticket activity."}
          </p>
          <Button
            size="sm"
            variant="outline"
            aria-label="Try final update again"
            disabled={Date.now() < retryAt}
            onClick={() => {
              if (data && fingerprint !== null && data.stage_settings_fingerprint !== fingerprint)
                void client.invalidateQueries({
                  queryKey: factoryKeys.settings(projectId),
                  exact: true,
                });
              if (ahead)
                void client.invalidateQueries({
                  queryKey: factoryKeys.ticket(projectId, ticket.id),
                  exact: true,
                });
              else if (fingerprint !== null) void query.refetch();
              else {
                setDigest(null);
                retryDigest((value) => value + 1);
              }
            }}
          >
            Try again
          </Button>
        </div>
      )}
    </section>
  );
}

function FinalResultMarkdown({
  projectId,
  result,
  fallbackSessionId,
}: {
  projectId: string;
  result: Extract<TicketFinalResult, { state: "present" }>["result"];
  fallbackSessionId: string | null;
}) {
  const readable = useSessionReadable(result.session_id);
  return (
    <TicketMarkdown
      projectId={projectId}
      sessionId={readable ? result.session_id : fallbackSessionId}
    >
      {result.text}
    </TicketMarkdown>
  );
}
