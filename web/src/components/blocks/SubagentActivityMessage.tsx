import { BotIcon } from "lucide-react";
import { SubagentIdentityBadges } from "@/components/SubagentIdentityBadges";
import { useDescendantSession } from "@/hooks/useChildSessions";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useSession } from "@/hooks/useSession";
import { Link, useLocation } from "@/lib/routing";
import { sessionNavigationSearch } from "@/lib/sessionNavigation";
import { readSubagentActivity } from "@/lib/subagentActivity";
import { sessionOwnModel } from "@/lib/subagentIdentity";
import { useOpenSubagentInPanel } from "@/shell/subagentPanelOpener";

export function SubagentActivityMessage({
  data,
  conversationId = null,
}: {
  data: Record<string, unknown>;
  /** The transcript's session; the "Started" marker reads the child's identity from its list. */
  conversationId?: string | null;
}) {
  const { search } = useLocation();
  const isMobile = useIsMobileViewport();
  const openInPanel = useOpenSubagentInPanel();
  const activity = readSubagentActivity(data);
  if (!activity) return null;
  const params = new URLSearchParams(sessionNavigationSearch(search));
  if (isMobile) params.set("view", "chat");
  else params.set("panel", "agents");
  const to = {
    pathname: `/c/${encodeURIComponent(activity.sessionId)}`,
    search: params.toString(),
  };
  let label = activity.phase === "delegated" ? "Started" : "Completed";
  if (activity.phase === "returned") {
    if (activity.status === "failed") label = "Failed";
    if (["cancelled", "killed", "stopped"].includes(activity.status ?? "")) label = "Stopped";
  }
  return (
    <div
      className="not-prose flex w-full items-center gap-2 py-2 text-sm text-muted-foreground"
      data-testid="subagent-activity"
      data-phase={activity.phase}
      data-child-session-id={activity.sessionId}
    >
      <span aria-hidden="true" className="min-w-0 flex-1 border-t border-dashed border-border" />
      <div className="flex min-w-0 max-w-[85%] items-center gap-1.5 rounded-full border border-transparent px-3 py-1 text-center transition-colors hover:border-border focus-within:border-border">
        <BotIcon aria-hidden="true" className="size-4 shrink-0" />
        <span className="min-w-0 break-words">
          {label}{" "}
          <Link
            to={to}
            onClick={(event) => {
              openInPanel(activity.sessionId, event);
            }}
            className="rounded-sm font-normal text-foreground hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {activity.title}
          </Link>
        </span>
        {activity.phase === "delegated" && conversationId !== null && (
          <SubagentActivityIdentity
            conversationId={conversationId}
            childSessionId={activity.sessionId}
            title={activity.title}
          />
        )}
      </div>
      <span aria-hidden="true" className="min-w-0 flex-1 border-t border-dashed border-border" />
    </div>
  );
}

/** The started sub-agent's type and model, read from the transcript session's cached child list. */
function SubagentActivityIdentity({
  conversationId,
  childSessionId,
  title,
}: {
  conversationId: string;
  childSessionId: string;
  title: string;
}) {
  const child = useDescendantSession(conversationId, childSessionId);
  const parentModel = sessionOwnModel(useSession(conversationId).session);
  if (!child) return null;
  return (
    <SubagentIdentityBadges
      agentType={child.agent_type}
      model={child.model}
      parentModel={parentModel}
      hideAgentType={child.agent_type?.toLowerCase() === title.toLowerCase()}
      className="shrink"
    />
  );
}
