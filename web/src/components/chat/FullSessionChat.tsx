import { SideChatPane } from "@/components/chat/SideChatPane";
import { SessionSharedContext } from "@/components/chat/chatBubbleParts";
import { useCanEdit } from "@/hooks/usePermissions";
import { useSession } from "@/hooks/useSession";
import { useSessionShared } from "@/hooks/useSessionShared";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { readOnlyReasonForSessionLabels } from "@/lib/sessionCapabilities";

/** An existing session's full history and its own composer, read-only when it can't take turns. */
export function FullSessionChat({
  sessionId,
  evenComposerPadding = false,
  transcriptTopInset,
  composerOnly = false,
  emptyStatus,
  onSent,
  onSubmission,
}: {
  sessionId: string;
  /** Space below the composer matches its sides, for a pane that frames it on all edges. */
  evenComposerPadding?: boolean;
  /** Extra room above the transcript, as a CSS length, for a header laid over it. */
  transcriptTopInset?: string;
  /** Only the session's composer, without its transcript. */
  composerOnly?: boolean;
  /** Shown with a spinner in place of "No messages yet", for a send on its way. */
  emptyStatus?: string;
  /** Called after the composer sends or queues a message. */
  onSent?: () => void;
  /** Told the stable id of each message the composer sends now. */
  onSubmission?: (stableId: string) => void;
}) {
  const { session } = useSession(sessionId);
  const factoryEnabled = isFeatureEnabled(useServerInfo(), "factory");
  const isSessionShared = useSessionShared(
    factoryEnabled ? sessionId : null,
    factoryEnabled ? session?.projectId : null,
  );
  const canEdit = useCanEdit(sessionId);
  const readOnlyReason = readOnlyReasonForSessionLabels(session, null);
  return (
    <SessionSharedContext.Provider value={factoryEnabled && isSessionShared}>
      <div className={composerOnly ? undefined : "min-h-0 flex-1"}>
        <SideChatPane
          childId={sessionId}
          fullSession
          evenComposerPadding={evenComposerPadding}
          transcriptTopInset={transcriptTopInset}
          composerOnly={composerOnly}
          emptyStatus={emptyStatus}
          onSent={onSent}
          onSubmission={onSubmission}
          readOnly={!canEdit || session === null || readOnlyReason !== null}
        />
      </div>
      {readOnlyReason && (
        <p className="px-4 py-2 text-sm text-muted-foreground">{readOnlyReason}</p>
      )}
    </SessionSharedContext.Provider>
  );
}
