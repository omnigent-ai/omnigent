import { A2uiSurface } from "@a2ui/react";
import type { ActionPayload } from "@a2ui/web_core";
import { Component, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";

import {
  useScopedConversationId,
  useScopedConversationValue,
} from "@/components/chat/conversationScope";
import { Button } from "@/components/ui/button";
import { useCanEdit } from "@/hooks/usePermissions";
import { a2uiSurfaceIndexFor } from "@/lib/a2uiSurfaces";
import type { A2uiSurfaceRecord } from "@/lib/a2uiSurfaceIndex";
import { useChatStore, type ConversationState } from "@/store/chatStore";

import { submitAction, type ActionResult } from "./actions";
import {
  deriveSurfaceInteraction,
  SurfaceInteractionContext,
  type SurfaceInteraction,
} from "./interaction";
import { asReactSurface } from "./reactCatalog";
import {
  addActionHandler,
  rendererFor,
  syncInstance,
  watchExpandedBudget,
} from "./sessionRenderer";

interface LocalActionState {
  submitting: boolean;
  /** Components this view submitted, at the revision it submitted them. */
  consumed: { revision: number; componentIds: string[] };
  closed: boolean;
  forbidden: boolean;
  error: string | null;
  notice: string | null;
}

const IDLE: LocalActionState = {
  submitting: false,
  consumed: { revision: 0, componentIds: [] },
  closed: false,
  forbidden: false,
  error: null,
  notice: null,
};

function stateLabel(interaction: SurfaceInteraction): string {
  switch (interaction.state) {
    case "live":
      return interaction.consumedComponentIds.length > 0 ? "Submitted" : "Open";
    case "submitting":
      return "Sending…";
    case "closed":
      return "Closed";
    case "historical":
      return "Historical";
    case "readOnly":
      return "Read-only";
    case "error":
      return "Error";
  }
}

function consumedAt(
  consumed: LocalActionState["consumed"],
  revision: number,
  componentId: string,
): LocalActionState["consumed"] {
  const current = consumed.revision === revision ? consumed.componentIds : [];
  return { revision, componentIds: [...current, componentId] };
}

function rawMessages(record: A2uiSurfaceRecord | undefined): unknown[] {
  if (!record) return [];
  return [...record.revisions.keys()]
    .sort((a, b) => a - b)
    .flatMap((revision) => record.revisions.get(revision)?.messages ?? []);
}

/** The surface's messages behind a disclosure, when it can't render; no actions. */
function SurfaceFallback({ record }: { record: A2uiSurfaceRecord | undefined }) {
  return (
    <details data-testid="a2ui-surface-fallback" className="text-sm text-muted-foreground">
      <summary className="cursor-pointer">This form couldn't be shown</summary>
      <pre className="mt-2 max-h-80 overflow-auto rounded-md bg-muted p-2 text-xs">
        {JSON.stringify(rawMessages(record), null, 2)}
      </pre>
    </details>
  );
}

class SurfaceErrorBoundary extends Component<
  { fallback: ReactNode; onError: () => void; children: ReactNode },
  { failed: boolean }
> {
  override state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  override componentDidCatch() {
    this.props.onError();
  }
  override render() {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

/** A live A2UI surface: folds the instance's mutations and submits its actions. */
export default function A2uiSurfaceBlock({
  instanceId,
  title,
}: {
  instanceId: string;
  title: string;
}) {
  const sessionId = useScopedConversationId();
  const index = useScopedConversationValue(a2uiSurfaceIndexFor);
  const appliedThrough = useScopedConversationValue(
    (state: ConversationState) =>
      a2uiSurfaceIndexFor(state).record(instanceId)?.appliedThrough ?? 0,
  );
  const open = useScopedConversationValue(
    (state: ConversationState) =>
      state.a2uiOpenSurfaces.find((entry) => entry.instanceId === instanceId) ?? null,
  );
  // A selector, not derived in render: a later revision changes it without a new index.
  const missing = useScopedConversationValue((state: ConversationState) =>
    a2uiSurfaceIndexFor(state).missingBefore(instanceId, open?.revision),
  );
  const recordClosed = useScopedConversationValue(
    (state: ConversationState) => a2uiSurfaceIndexFor(state).record(instanceId)?.closed ?? false,
  );
  const fetchFailed = useScopedConversationValue((state: ConversationState) =>
    state.a2uiFetchFailures.includes(instanceId),
  );
  const record = index.record(instanceId);
  const producer = record?.producer ?? open?.producer ?? null;
  const interactive = (record?.interactive ?? open?.interactive ?? false) === true;
  const canEdit = useCanEdit(sessionId ?? "");
  const [local, setLocal] = useState<LocalActionState>(IDLE);
  const [, setFailures] = useState(0);
  const [renderFailed, setRenderFailed] = useState(false);

  const renderer = rendererFor(index);
  // Before the surface exists nothing is subscribed to it, so its first revisions
  // apply here and the first paint has it; later ones apply in the layout effect.
  if (!renderer.processor.getSurface(instanceId)) syncInstance(renderer, index, instanceId);
  useLayoutEffect(() => {
    if (syncInstance(renderer, index, instanceId)) setFailures((count) => count + 1);
  }, [renderer, index, instanceId, appliedThrough]);
  const surface = renderer.processor.getSurface(instanceId);
  const processingFailed = renderer.failed.has(instanceId);
  useLayoutEffect(() => {
    if (!surface || processingFailed) return undefined;
    return watchExpandedBudget(renderer, instanceId, () => setFailures((count) => count + 1));
  }, [renderer, instanceId, surface, processingFailed]);
  const failed = processingFailed || renderFailed || fetchFailed;

  const interaction = deriveSurfaceInteraction({
    failed,
    closed: recordClosed || local.closed,
    open: open !== null,
    interactive,
    canEdit: canEdit && !local.forbidden,
    submitting: local.submitting,
    // The server consumes buttons per revision, so a new revision starts with none used.
    consumedComponentIds: [
      ...(open?.consumedRevision === appliedThrough ? open.consumedComponentIds : []),
      ...(local.consumed.revision === appliedThrough ? local.consumed.componentIds : []),
    ],
  });

  // A gap in the revisions (a live revision ahead of history) is filled from the server.
  useEffect(() => {
    if (missing !== null && sessionId !== null) {
      void useChatStore.getState().loadA2uiSurfaceMutations(instanceId, sessionId);
    }
  }, [missing, instanceId, sessionId]);

  // Set before the first await, so a second dispatch before the re-render is dropped.
  const inFlight = useRef(false);
  const latest = useRef({ sessionId, revision: appliedThrough, interaction });
  latest.current = { sessionId, revision: appliedThrough, interaction };

  useEffect(() => {
    const handle = async (payload: ActionPayload) => {
      const { sessionId: session, revision, interaction: current } = latest.current;
      if (!session || current.state !== "live") return;
      const componentId = payload.sourceComponentId;
      if (current.consumedComponentIds.includes(componentId) || inFlight.current) return;
      inFlight.current = true;
      setLocal((state) => ({ ...state, submitting: true, error: null, notice: null }));
      let result: ActionResult;
      try {
        result = await submitAction(session, instanceId, {
          revision,
          componentId,
          name: payload.name,
          context: payload.context,
        });
      } catch (error) {
        // Never leave the form submitting: an unexpected throw is shown like a network error.
        result = {
          kind: "network",
          message: error instanceof Error ? error.message : String(error),
        };
      } finally {
        inFlight.current = false;
      }
      setLocal((state) => {
        const next = { ...state, submitting: false };
        switch (result.kind) {
          case "accepted":
            return { ...next, consumed: consumedAt(state.consumed, revision, componentId) };
          case "conflict":
            if (result.code === "CONSUMED")
              return { ...next, consumed: consumedAt(state.consumed, revision, componentId) };
            if (result.code === "CLOSED") return { ...next, closed: true };
            return { ...next, notice: "This form changed. Check it and submit again." };
          case "forbidden":
            return { ...next, forbidden: true };
          case "rejected":
          case "network":
            return { ...next, error: result.message };
        }
      });
      if (result.kind === "conflict" && result.code === "STALE_REVISION") {
        void useChatStore.getState().loadA2uiSurfaceMutations(instanceId, session);
      }
    };
    return addActionHandler(renderer, instanceId, (payload) => void handle(payload));
  }, [renderer, instanceId]);

  const producerLabel =
    producer === null
      ? null
      : producer.kind === "mcp"
        ? `MCP · ${producer.name}`
        : `by ${producer.name}`;
  const fallback = <SurfaceFallback record={record} />;

  return (
    <section
      aria-label={title}
      className="not-prose my-2 flex flex-col gap-3 rounded-xl border border-border p-3"
    >
      <header className="flex min-w-0 items-center gap-2 text-sm">
        <span className="min-w-0 truncate font-medium text-foreground">{title}</span>
        {/* The title wins a narrow header: the producer label takes nearly all the shrinking. */}
        {producerLabel ? (
          <span className="min-w-0 shrink-[999] truncate text-muted-foreground">
            {producerLabel}
          </span>
        ) : null}
        <span
          data-testid="a2ui-surface-state"
          className="ml-auto shrink-0 rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground"
        >
          {stateLabel(interaction)}
        </span>
      </header>
      {fetchFailed ? (
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          <span>Couldn't load this form</span>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() =>
              sessionId !== null &&
              void useChatStore.getState().loadA2uiSurfaceMutations(instanceId, sessionId)
            }
          >
            Retry
          </Button>
        </div>
      ) : processingFailed ? (
        fallback
      ) : surface ? (
        <SurfaceErrorBoundary fallback={fallback} onError={() => setRenderFailed(true)}>
          <SurfaceInteractionContext.Provider value={interaction}>
            <A2uiSurface surface={asReactSurface(surface)} />
          </SurfaceInteractionContext.Provider>
        </SurfaceErrorBoundary>
      ) : (
        <p className="text-sm text-muted-foreground">Loading form…</p>
      )}
      {local.error !== null ? (
        <p role="alert" className="text-xs text-destructive">
          This action couldn't be sent: {local.error}
        </p>
      ) : null}
      {local.notice !== null ? (
        <p role="status" className="text-xs text-muted-foreground">
          {local.notice}
        </p>
      ) : null}
    </section>
  );
}
