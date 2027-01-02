/**
 * Standalone approval page for URL-mode elicitations.
 *
 * Reached via `/approve/:sessionId/:elicitationId` — the URL the
 * REPL displays when a policy returns ASK in URL mode. Fetches the
 * elicitation state from
 * `GET /v1/sessions/{sid}/elicitations/{eid}` and renders
 * approve/reject controls using the same design system as the
 * inline `ApprovalCard`.
 *
 * Main states:
 * - **Loading** — fetching the elicitation.
 * - **Pending** — approve/reject buttons shown.
 * - **Recovering** — native delivery is unconfirmed; keep checking for the request.
 * - **Resolved** — the elicitation was already resolved, timed out,
 *   or the id is unknown.
 */

import { useDocumentTitle } from "@/lib/documentTitle";
import { ApprovalCard } from "@/components/blocks/ApprovalCard";
import {
  parseNativePermissionDelivery,
  type NativePermissionDelivery,
} from "@/lib/nativePermissionDelivery";
import { useCallback, useEffect, useRef, useState } from "react";
import { useParams } from "@/lib/routing";
import { CheckIcon, MessageCircleQuestionMark, XIcon } from "lucide-react";
import { ElicitationMessage } from "@/components/blocks/ElicitationMessage";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { authenticatedFetch } from "@/lib/identity";
import { rateLimitRefusalCount, registerRateLimitRecovery } from "@/lib/throttleWindow";
import { formatPreview } from "@/lib/previewFormat";
import { readOnlyReasonForSessionLabels } from "@/lib/sessionCapabilities";
import { ApiError, EXPIRED_ANSWER_HEADERS, getSessionSlim } from "@/lib/sessionsApi";
import { fileEditRequestFromWire } from "@/lib/toolEditDiff";

interface ElicitationData {
  status: "pending" | "resolved";
  resolution?: "unanswered" | "confirmed";
  message?: string;
  phase?: string;
  policy_name?: string;
  content_preview?: string;
  native_delivery?: NativePermissionDelivery;
  permission_directories?: string[];
  file_edit?: unknown;
}

type PageState =
  | { kind: "loading" }
  | { kind: "pending"; data: ElicitationData }
  | { kind: "resolved" }
  | { kind: "expired"; message: string }
  | { kind: "recovering" }
  // `sending` until the server accepts the verdict: a rate-limited one is still being retried.
  | { kind: "submitted"; action: "accept" | "decline" | "cancel"; sending: boolean }
  | { kind: "error"; message: string };

export function ApprovePage() {
  useDocumentTitle("Approval request");
  const { sessionId, elicitationId } = useParams<{
    sessionId: string;
    elicitationId: string;
  }>();
  const [state, setState] = useState<PageState>({ kind: "loading" });
  const [refreshAttempt, setRefreshAttempt] = useState(0);
  const [answerInFlight, setAnswerInFlight] = useState(false);
  useEffect(() => setAnswerInFlight(false), [sessionId, elicitationId]);
  // Whether the session takes a verdict; no verdict is offered until the read says so.
  const [sessionCheck, setSessionCheck] = useState<
    "checking" | "answerable" | "read-only" | "unavailable"
  >("checking");
  const [sessionCheckAttempt, setSessionCheckAttempt] = useState(0);
  const verdictBlocked = sessionCheck !== "answerable";

  useEffect(() => {
    setSessionCheck("checking");
    if (!sessionId) return;
    let cancelled = false;
    let stopRecovery: (() => void) | null = null;
    const read = async () => {
      try {
        const session = await getSessionSlim(sessionId, { refreshState: true });
        stopRecovery?.();
        stopRecovery = null;
        if (!cancelled) {
          setSessionCheck(
            readOnlyReasonForSessionLabels(session, null) !== null ? "read-only" : "answerable",
          );
        }
      } catch (err) {
        // A rate-limited read is read again through the page's recovery, as the
        // request's own load is; any other failure offers a Retry.
        const rateLimited = err instanceof ApiError && err.status === 429;
        if (!rateLimited) {
          stopRecovery?.();
          stopRecovery = null;
          if (!cancelled) setSessionCheck("unavailable");
        }
        if (cancelled || !rateLimited) return;
        stopRecovery ??= registerRateLimitRecovery(async () => {
          const refusalsBefore = rateLimitRefusalCount();
          await read();
          return rateLimitRefusalCount() > refusalsBefore;
        });
      }
    };
    void read();
    return () => {
      cancelled = true;
      stopRecovery?.();
    };
  }, [sessionId, sessionCheckAttempt]);
  const submission = useRef<{ revision: number; pending: boolean; attempt?: string }>({
    revision: 0,
    pending: false,
  });

  useEffect(() => {
    if (!sessionId || !elicitationId) {
      setState({ kind: "error", message: "Missing session or elicitation ID" });
      return;
    }
    let cancelled = false;
    let polling = false;
    let nativeDeliverySeen = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let stopRecovery: (() => void) | null = null;
    // Expiry drops earlier reads by revision; a later read replaces it only with a re-ask.
    const showRead = (next: PageState) =>
      setState((current) =>
        current.kind === "expired" && next.kind !== "pending" ? current : next,
      );
    const load = async () => {
      const revision = submission.current.revision;
      try {
        const res = await authenticatedFetch(
          `/v1/sessions/${encodeURIComponent(sessionId)}/elicitations/${encodeURIComponent(elicitationId)}`,
        );
        if (cancelled) return;
        if (res.status !== 429) {
          stopRecovery?.();
          stopRecovery = null;
        }
        if (!res.ok) {
          if (polling || revision !== submission.current.revision) return;
          if (res.status === 429) {
            // Not an answer: the page's rate-limit recovery loads it again once the
            // limit lets it, and the page shows it's still loading meanwhile.
            stopRecovery ??= registerRateLimitRecovery(async () => {
              const refusalsBefore = rateLimitRefusalCount();
              await load();
              return rateLimitRefusalCount() > refusalsBefore;
            });
            return;
          }
          // The server shows a request only to people who can answer it.
          const message =
            res.status === 403
              ? "Only people with edit access can answer this request."
              : `Server error: ${res.status}`;
          showRead({ kind: "error", message });
          return;
        }
        const data: ElicitationData = await res.json();
        if (cancelled) return;
        data.native_delivery = parseNativePermissionDelivery(data.native_delivery);
        nativeDeliverySeen ||= Boolean(data.native_delivery) || data.resolution === "unanswered";
        polling =
          (nativeDeliverySeen && data.resolution !== "confirmed") ||
          (data.status !== "resolved" && revision !== submission.current.revision);
        if (data.status === "resolved") {
          // A generic resolved read can't tell delivery from expiry; a pending answer's reply can.
          if (submission.current.pending && !nativeDeliverySeen && data.resolution !== "confirmed")
            return;
          submission.current = { revision: submission.current.revision + 1, pending: false };
          showRead({ kind: polling ? "recovering" : "resolved" });
        } else if (revision === submission.current.revision) {
          // A new server attempt supersedes the POST still waiting on its response.
          if (
            data.native_delivery &&
            submission.current.attempt &&
            data.native_delivery.attempt !== submission.current.attempt
          ) {
            submission.current = { revision: revision + 1, pending: false };
          }
          if (!submission.current.pending) showRead({ kind: "pending", data });
        }
      } catch (err) {
        if (!cancelled && !polling && revision === submission.current.revision) {
          showRead({ kind: "error", message: `Failed to load: ${String(err)}` });
        }
      } finally {
        if (!cancelled && polling) timer = setTimeout(() => void load(), 1000);
      }
    };
    void load();
    return () => {
      cancelled = true;
      clearTimeout(timer);
      stopRecovery?.();
    };
  }, [sessionId, elicitationId, refreshAttempt]);

  const submit = useCallback(
    async (
      action: "accept" | "decline" | "cancel",
      content?: Record<string, unknown>,
      meta?: Record<string, unknown>,
    ) => {
      if (!sessionId || !elicitationId || verdictBlocked || submission.current.pending) {
        return;
      }
      const submitted = {
        revision: submission.current.revision + 1,
        pending: true,
        attempt: state.kind === "pending" ? state.data.native_delivery?.attempt : undefined,
      };
      submission.current = submitted;
      if (state.kind === "pending" && state.data.native_delivery) {
        setState({
          kind: "pending",
          data: {
            ...state.data,
            native_delivery: { ...state.data.native_delivery, state: "sending", action },
          },
        });
      } else {
        setState({ kind: "submitted", action, sending: true });
      }
      try {
        const res = await authenticatedFetch(
          `/v1/sessions/${encodeURIComponent(sessionId)}/elicitations/${encodeURIComponent(elicitationId)}/resolve`,
          {
            method: "POST",
            // Waits out a rate limit and sends it again, like the in-chat card's approve().
            retryRateLimited: true,
            headers: { "Content-Type": "application/json", ...EXPIRED_ANSWER_HEADERS },
            body: JSON.stringify({
              action,
              ...(content ? { content } : {}),
              ...(meta ? { _meta: meta } : {}),
            }),
          },
        );
        const reply = res.ok
          ? await res.json()
          : res.status === 409
            ? await res.json().catch(() => null)
            : null;
        if (submission.current === submitted) {
          if (
            reply?.already_answered === true ||
            (res.status === 409 && reply?.error?.code === "parent_answer_in_flight")
          ) {
            submitted.pending = false;
            if (state.kind === "pending") setState({ kind: "pending", data: state.data });
            setAnswerInFlight(true);
            setRefreshAttempt((attempt) => attempt + 1);
          } else if (res.status === 409 && reply?.error?.code === "elicitation_expired") {
            submission.current = { revision: submitted.revision + 1, pending: false };
            setState({
              kind: "expired",
              message:
                typeof reply.error.message === "string" && reply.error.message
                  ? reply.error.message
                  : "The agent stopped waiting before this answer arrived, so it was not delivered.",
            });
            // The hook may have asked again before this reply arrived.
            setRefreshAttempt((attempt) => attempt + 1);
          } else if (!res.ok) setState({ kind: "error", message: `Resolve failed: ${res.status}` });
          else
            setState((current) =>
              current.kind === "submitted"
                ? { kind: "submitted", action, sending: false }
                : current,
            );
        }
      } catch (err) {
        if (submission.current === submitted) {
          setState({ kind: "error", message: `Network error: ${String(err)}` });
        }
      } finally {
        submitted.pending = false;
      }
    },
    [sessionId, elicitationId, state, verdictBlocked],
  );

  const fileEdit = state.kind === "pending" ? fileEditRequestFromWire(state.data.file_edit) : null;
  const sessionCheckRetry = (
    <div className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
      <span>Couldn't check whether this session can take an answer.</span>
      <Button
        size="sm"
        variant="outline"
        onClick={() => setSessionCheckAttempt((attempt) => attempt + 1)}
        componentId="approve.retry_session_check"
      >
        Retry
      </Button>
    </div>
  );
  const usesApprovalCard =
    state.kind === "pending" &&
    (Boolean(state.data.native_delivery) ||
      Boolean(state.data.permission_directories?.length) ||
      fileEdit !== null);

  return (
    <div className="mx-auto flex min-h-screen max-w-xl items-center justify-center p-6">
      {(state.kind === "loading" || (state.kind === "pending" && sessionCheck === "checking")) && (
        <Alert className="flex flex-col gap-2 py-4 px-5">
          <AlertTitle className="text-ui">Loading elicitation…</AlertTitle>
        </Alert>
      )}

      {state.kind === "recovering" && (
        <Alert className="flex flex-col gap-2 py-4 px-5">
          <AlertTitle className="text-ui">Delivery unconfirmed</AlertTitle>
          <AlertDescription className="text-sm">
            The approval request is temporarily unavailable. Checking for recovery…
          </AlertDescription>
        </Alert>
      )}

      {state.kind === "resolved" && (
        <Alert className="flex flex-col gap-2 border-muted py-4 px-5">
          <AlertTitle className="text-ui">Elicitation resolved</AlertTitle>
          <AlertDescription className="text-sm">
            This approval request is no longer pending. It may have been resolved, timed out, or
            cancelled.
          </AlertDescription>
        </Alert>
      )}

      {state.kind === "expired" && (
        <Alert className="flex flex-col gap-2 border-muted py-4 px-5">
          <AlertTitle className="text-ui">Prompt expired</AlertTitle>
          <AlertDescription className="text-sm">{state.message}</AlertDescription>
        </Alert>
      )}

      {state.kind === "pending" && answerInFlight && (
        <Alert>
          <AlertDescription>
            Another answer to this prompt is being delivered. Reload if it's still pending.
          </AlertDescription>
        </Alert>
      )}

      {state.kind === "error" && (
        <Alert variant="destructive" className="flex flex-col gap-2 py-4 px-5">
          <AlertTitle className="text-ui">Error</AlertTitle>
          <AlertDescription className="text-sm">{state.message}</AlertDescription>
        </Alert>
      )}

      {state.kind === "submitted" && (
        <Alert className="flex flex-col gap-1 border-muted py-4 px-5">
          <AlertTitle className="flex items-center gap-2 text-ui">
            {state.action === "accept" ? (
              <>
                <CheckIcon className="size-4 text-success" />
                Approved
              </>
            ) : (
              <>
                <XIcon className="size-4 text-destructive" />
                Rejected
              </>
            )}
          </AlertTitle>
          <AlertDescription className="text-sm">
            {state.sending
              ? "Sending your answer. Keep this page open until it's sent."
              : "You can close this page."}
          </AlertDescription>
        </Alert>
      )}

      {state.kind === "pending" && usesApprovalCard && sessionCheck === "unavailable" && (
        <Alert className="flex flex-col gap-2 py-4 px-5">{sessionCheckRetry}</Alert>
      )}
      {state.kind === "pending" &&
        usesApprovalCard &&
        (sessionCheck === "answerable" || sessionCheck === "read-only") && (
          <ApprovalCard
            elicitationId={elicitationId!}
            message={state.data.message ?? ""}
            phase={state.data.phase ?? ""}
            policyName={state.data.policy_name ?? ""}
            contentPreview={state.data.content_preview ?? ""}
            requestedSchema={{}}
            status="pending"
            response={null}
            nativeDelivery={state.data.native_delivery}
            permissionDirectories={state.data.permission_directories}
            fileEdit={fileEdit}
            readOnly={sessionCheck === "read-only"}
            onSubmit={(_id, action, content, meta) => void submit(action, content, meta)}
          />
        )}
      {state.kind === "pending" && !usesApprovalCard && sessionCheck !== "checking" && (
        <Alert className="flex flex-col gap-3 py-4 px-5">
          <AlertTitle className="flex items-center gap-2 text-ui">
            <MessageCircleQuestionMark className="size-4 text-yellow-600 dark:text-yellow-400" />
            Approval required
            {state.data.policy_name && (
              <span className="text-muted-foreground text-sm">· {state.data.policy_name}</span>
            )}
            {state.data.phase && (
              <span className="text-muted-foreground text-sm">({state.data.phase})</span>
            )}
          </AlertTitle>
          <AlertDescription className="flex flex-col gap-2">
            <ElicitationMessage message={state.data.message ?? ""} />
            {state.data.content_preview && (
              <pre className="max-h-64 overflow-y-auto rounded bg-muted px-2 py-1 font-mono text-sm whitespace-pre-wrap break-words">
                {formatPreview(state.data.content_preview)}
              </pre>
            )}
            {sessionCheck === "unavailable" ? (
              sessionCheckRetry
            ) : sessionCheck === "read-only" ? (
              <span className="text-sm text-muted-foreground">This session is read-only.</span>
            ) : (
              <div className="flex flex-wrap gap-2 pt-1">
                <Button
                  size="sm"
                  onClick={() => void submit("accept")}
                  componentId="approve.approve"
                >
                  <CheckIcon className="mr-1 size-3.5" />
                  Approve
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => void submit("decline")}
                  componentId="approve.reject"
                >
                  <XIcon className="mr-1 size-3.5" />
                  Reject
                </Button>
              </div>
            )}
          </AlertDescription>
        </Alert>
      )}
    </div>
  );
}
