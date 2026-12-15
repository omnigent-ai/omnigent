import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { useSession } from "@/hooks/useSession";
import { useSkills } from "@/hooks/useSkills";
import type { ProjectIdentity } from "@/lib/factoryApi";
import { isNativeTerminalSession } from "@/lib/nativeCodingAgents";
import { useNavigate, useSearchParams } from "@/lib/routing";
import { useChatStore } from "@/store/chatStore";
import { projectOpenLeadSearch } from "./projectHomeNavigation";
import { useFactoryLead, useStartFactoryLead } from "./useFactoryLead";

/** The Lead skill that drafts a new project's mandate and team with its owner. */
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
  // The panels may change while the Lead starts; opening its chat starts from the latest ones.
  const latestSearch = useRef(search);
  useEffect(() => {
    latestSearch.current = search;
  }, [search]);
  // The Lead session the command goes to, once known; then the prompt has done its job.
  const [target, setTarget] = useState<string | null>(null);
  const [sent, setSent] = useState(false);
  const identities = data?.data;
  if (sent || !projectNeedsSetup(mandate, identities)) return null;
  const leadSession = identities?.find((identity) => identity.is_lead)?.active_session_id ?? null;
  const openLead = () => void navigate(`?${projectOpenLeadSearch(latestSearch.current)}`);

  async function setUp() {
    let sessionId = leadSession;
    if (sessionId === null) {
      try {
        sessionId = (await startLead.mutateAsync(projectId)).session_id;
      } catch {
        // The Lead request says why the Lead didn't start and opens Team, where it starts.
        openLead();
        return;
      }
    }
    setTarget(sessionId);
    openLead();
  }

  const busy = startLead.isPending || target !== null;
  return (
    <section
      aria-label="Set up this project"
      className="mx-4 mb-3 flex flex-wrap items-center gap-3 rounded-lg border bg-card px-4 py-3"
    >
      <p className="min-w-0 flex-1 text-sm text-muted-foreground">
        The Lead can draft this project&apos;s goals, scope and team with you.
      </p>
      <Button size="sm" loading={busy} onClick={() => void setUp()}>
        Set up my project
      </Button>
      {target !== null && <SetupCommand sessionId={target} onSent={() => setSent(true)} />}
    </section>
  );
}

/**
 * Sends `/setup-project` to *sessionId* the way its chat's composer sends typed text: a
 * skill invocation when the session offers the skill, otherwise the text itself, which a
 * native terminal reads as its own command.
 */
function SetupCommand({ sessionId, onSent }: { sessionId: string; onSent: () => void }) {
  const { session } = useSession(sessionId);
  // A native terminal reads slash commands itself, so it gets the text and no catalog.
  const native = isNativeTerminalSession(session);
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
    // Until the session is read, its catalog is still on its way.
    starting: session === null,
  });
  const dispatched = useRef(false);
  const agentId = session?.agentId ?? null;
  const offered = skills.some((skill) => skill.name === SETUP_PROJECT_SKILL);
  useEffect(() => {
    if (dispatched.current || agentId === null || skillsStatus === "loading") return;
    dispatched.current = true;
    const chat = useChatStore.getState();
    const options = { pinnedConversationId: sessionId };
    void (offered
      ? chat.sendSlashCommand(SETUP_PROJECT_SKILL, "", agentId, options)
      : chat.send(`/${SETUP_PROJECT_SKILL}`, agentId, undefined, options));
    onSent();
  }, [agentId, offered, onSent, sessionId, skillsStatus]);
  return null;
}
