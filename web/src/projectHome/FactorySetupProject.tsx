import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useSession } from "@/hooks/useSession";
import { useSkills } from "@/hooks/useSkills";
import type { ProjectIdentity } from "@/lib/factoryApi";
import { isNativeTerminalSession } from "@/lib/nativeCodingAgents";
import { useNavigate, useSearchParams } from "@/lib/routing";
import { useChatStore } from "@/store/chatStore";
import { projectOpenLeadSearch } from "./projectHomeNavigation";
import { useFactoryLead, useStartFactoryLead } from "./useFactoryLead";
import { usePendingMandateProposals } from "./usePendingMandateProposals";

/** The Lead skill that drafts a new project's mandate with its owner. */
export const SETUP_PROJECT_SKILL = "setup-project";

/** A project still needs setup while it has no mandate and its team is just the Lead. */
export function projectNeedsSetup(
  mandate: string | undefined,
  identities: readonly ProjectIdentity[] | undefined,
): boolean {
  if ((mandate ?? "").trim() !== "" || identities === undefined) return false;
  const active = identities.filter((identity) => !identity.retired);
  return active.length > 0 && active.every((identity) => identity.is_lead);
}

/** How long a click waits for the Lead's session and its skills before giving up. */
const SEND_WAIT_MS = 30_000;

/**
 * "Set up my project" above the board: it opens the Lead's chat, starting the Lead first when
 * it has no session, and sends `/setup-project` there as if the owner typed it.
 */
export function FactorySetupProject({
  projectId,
  mandate,
}: {
  projectId: string;
  mandate: string;
}) {
  const { data } = useFactoryLead(projectId);
  const startLead = useStartFactoryLead();
  const navigate = useNavigate();
  const [search] = useSearchParams();
  // The Lead session the command goes to, once known; then the prompt has done its job.
  const [target, setTarget] = useState<string | null>(null);
  const [sent, setSent] = useState(false);
  // A proposal waiting to be accepted means setup already ran; the board's ⋯ badge reads it too.
  const proposalsWaiting = usePendingMandateProposals(projectId, true, true) > 0;
  const failed = useCallback(() => {
    setTarget(null);
    toast.error(`Couldn’t send /${SETUP_PROJECT_SKILL} to the Lead. Try again.`);
  }, []);
  const identities = data?.data;
  if (sent || proposalsWaiting || !projectNeedsSetup(mandate, identities)) return null;
  const leadSession = identities?.find((identity) => identity.is_lead)?.active_session_id ?? null;

  async function setUp() {
    // The Lead request waits out the start below, and yields to a panel the viewer opens meanwhile.
    void navigate(`?${projectOpenLeadSearch(search)}`);
    let sessionId = leadSession;
    if (sessionId === null) {
      try {
        sessionId = (await startLead.mutateAsync(projectId)).session_id;
      } catch {
        // The Lead request says why the Lead didn't start and opens Team, where it starts.
        return;
      }
    }
    setTarget(sessionId);
  }

  const busy = startLead.isPending || target !== null;
  return (
    <section
      aria-label="Set up this project"
      className="mx-4 mb-3 flex flex-wrap items-center gap-3 rounded-lg border bg-card px-4 py-3"
    >
      <p className="min-w-0 flex-1 text-sm text-muted-foreground">
        The Lead can draft this project’s goals, scope and review rules with you.
      </p>
      <Button size="sm" loading={busy} onClick={() => void setUp()}>
        Set up my project
      </Button>
      {target !== null && (
        <SetupCommand sessionId={target} onSent={() => setSent(true)} onFailed={failed} />
      )}
    </section>
  );
}

/**
 * Sends `/setup-project` to *sessionId* the way its chat's composer sends typed text: a
 * skill invocation when the session offers the skill, otherwise the text itself, which a
 * native terminal reads as its own command. A session or catalog that can't be read fails.
 */
function SetupCommand({
  sessionId,
  onSent,
  onFailed,
}: {
  sessionId: string;
  onSent: () => void;
  onFailed: () => void;
}) {
  const { session, error } = useSession(sessionId);
  // A native terminal reads slash commands itself, so it gets the text and no catalog.
  const native = isNativeTerminalSession(session);
  // A session just started may not name its host and workspace yet; its catalog comes after.
  const located = Boolean(session?.hostId && session.workspace);
  const { skills, skillsStatus } = useSkills({
    target:
      session && !native && session.hostId && session.workspace
        ? {
            sessionId,
            scope: {
              hostId: session.hostId,
              harness: session.harness,
              workspace: session.workspace,
              agentId: session.agentId,
              subAgentName: session.subAgentName,
            },
          }
        : null,
    starting: session === null || (!native && !located),
  });
  const dispatched = useRef(false);
  const agentId = session?.agentId || null;
  const offered = skills.some((skill) => skill.name === SETUP_PROJECT_SKILL);
  const unreadable =
    error !== null || (session !== null && agentId === null) || skillsStatus === "error";
  useEffect(() => {
    const timer = window.setTimeout(() => {
      if (dispatched.current) return;
      dispatched.current = true;
      onFailed();
    }, SEND_WAIT_MS);
    return () => window.clearTimeout(timer);
  }, [onFailed]);
  useEffect(() => {
    if (dispatched.current) return;
    if (unreadable) {
      dispatched.current = true;
      onFailed();
      return;
    }
    if (agentId === null || skillsStatus === "loading") return;
    dispatched.current = true;
    const chat = useChatStore.getState();
    const options = { pinnedConversationId: sessionId };
    void (offered
      ? chat.sendSlashCommand(SETUP_PROJECT_SKILL, "", agentId, options)
      : // Not the composer's own message, so its retry state and restored draft stay as they are.
        chat.send(`/${SETUP_PROJECT_SKILL}`, agentId, undefined, { ...options, external: true }));
    onSent();
  }, [agentId, offered, onFailed, onSent, sessionId, skillsStatus, unreadable]);
  return null;
}
