import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { toast } from "sonner";
import { create } from "zustand";
import { Button } from "@/components/ui/button";
import { useConversationEntryState } from "@/hooks/useConversationEntryState";
import { useSession } from "@/hooks/useSession";
import { useSkills } from "@/hooks/useSkills";
import type { ProjectIdentity } from "@/lib/factoryApi";
import { nativeSkillCommand } from "@/lib/harnessSetup";
import { isNativeTerminalSession, nativeCodingAgentForSession } from "@/lib/nativeCodingAgents";
import { cn } from "@/lib/utils";
import { useNavigate, useSearchParams } from "@/lib/routing";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { projectOpenLeadSearch } from "./projectHomeNavigation";
import { useFactoryLead, useFactoryLeadSession, useFactoryLeadStart } from "./useFactoryLead";
import { usePendingMandateProposalsState } from "./usePendingMandateProposals";

/** The Lead skill that drafts a new project's mandate and sets up its team with its owner. */
export const SETUP_PROJECT_SKILL = "setup-project";

/** A project still needs setup while it has no mandate and its team is just the Lead. */
export function projectNeedsSetup(
  mandate: string | undefined,
  identities: readonly Pick<ProjectIdentity, "is_lead" | "retired">[] | undefined,
): boolean {
  if ((mandate ?? "").trim() !== "" || identities === undefined) return false;
  const active = identities.filter((identity) => !identity.retired);
  return active.length > 0 && active.every((identity) => identity.is_lead);
}

/** How long a click waits for the Lead's session and its skills before giving up. */
const SEND_WAIT_MS = 30_000;

interface SetupRun {
  /** The Lead session the command is going to, while it hasn't gone yet. */
  target: string | null;
  /** The command went out, so the prompt has done its job for this page session. */
  sent: boolean;
  /** The owner's brief, the text sent after the command, "" for none; a send clears it. */
  brief: string;
}

const IDLE_RUN: SetupRun = { target: null, sent: false, brief: "" };

/**
 * One run per project, shared by the prompt above the board and the one in the Lead's chat, so
 * a click in either hides both, and a send survives the prompt that started it unmounting.
 */
const useSetupRuns = create<{
  runs: Record<string, SetupRun>;
  update: (projectId: string, run: Partial<SetupRun>) => void;
}>((set) => ({
  runs: {},
  update: (projectId, run) =>
    set((state) => ({
      runs: { ...state.runs, [projectId]: { ...(state.runs[projectId] ?? IDLE_RUN), ...run } },
    })),
}));

/** Forgets every project's setup run, for tests that share this module's store. */
export function resetSetupRunsForTesting(): void {
  useSetupRuns.setState({ runs: {} });
}

function useSetupRun(projectId: string): SetupRun {
  return useSetupRuns((state) => state.runs[projectId] ?? IDLE_RUN);
}

/** What the Lead's empty chat shows while a setup command waits for it to start. */
export const LEAD_STARTING_STATUS = "Starting your project’s Lead…";

/**
 * Whether a setup command is queued for *sessionId* and hasn't gone out. Sending adds it to that
 * chat at once, and a failed send drops it, so either ends this.
 */
export function useSetupCommandQueued(projectId: string, sessionId: string | null): boolean {
  const target = useSetupRuns((state) => state.runs[projectId]?.target ?? null);
  return sessionId !== null && target === sessionId;
}

/**
 * Queues `/setup-project <brief>` for *projectId*, as if its owner had clicked "Set up my
 * project" and typed *brief* after the command. The project page's sender sends it to
 * *leadSessionId* once the page mounts for a viewer who can run setup. With no session, the
 * brief waits for the owner's next setup click, even if an earlier call named one. A blank
 * brief sends the bare command. Once this page session has sent the project's setup, there's
 * no click left to stand in for, so this does nothing.
 */
export function queueProjectSetup(
  projectId: string,
  { leadSessionId, brief }: { leadSessionId: string | null; brief: string },
): void {
  const store = useSetupRuns.getState();
  if (store.runs[projectId]?.sent) return;
  store.update(projectId, { brief: brief.trim(), target: leadSessionId });
}

/**
 * Whether the setup prompt shows, for a viewer *eligible* to run setup: until it has sent, while
 * no setup command is queued (a failed send brings it back), once no mandate proposal is known
 * to wait (the board's ⋯ badge reads the same query), and while the project still needs setup.
 * Callers pass the prompt anywhere only when this is true.
 */
export function useSetupPromptVisible(
  projectId: string,
  mandate: string | undefined,
  eligible: boolean,
): boolean {
  const { data } = useFactoryLead(projectId, eligible);
  const run = useSetupRun(projectId);
  // Until the proposals are read, one may already be waiting, so the prompt holds back.
  const proposals = usePendingMandateProposalsState(projectId, eligible, eligible);
  const noProposal = proposals.known && proposals.count === 0;
  return (
    eligible &&
    !run.sent &&
    run.target === null &&
    noProposal &&
    projectNeedsSetup(mandate, data?.data)
  );
}

/**
 * Whether a Lead chat's transcript is still empty, read from the state its chat shows. A chat
 * that isn't live or is still loading its history counts as not empty, so an ongoing setup
 * never gets the prompt, even for a moment after a reload.
 */
export function useLeadTranscriptEmpty(sessionId: string | null): boolean {
  const state = useConversationEntryState(sessionId);
  return (
    sessionId !== null &&
    conversationRegistry.has(sessionId) &&
    !state.loadingConversation &&
    state.blocks.length === 0 &&
    state.pendingUserMessages.length === 0 &&
    state.activeResponse === null
  );
}

const EXPLAIN_FACTORIES = "Explain how Factories work";

/** The active Lead already has a session, so both choices can send directly to this chat. */
export function FactoryLeadGreeting({
  projectId,
  sessionId,
  agentId,
  betaAvailable,
  children,
}: {
  projectId: string;
  sessionId: string;
  agentId: string;
  betaAvailable: boolean;
  children: ReactNode;
}) {
  const empty = useLeadTranscriptEmpty(sessionId);
  const run = useSetupRun(projectId);
  const update = useSetupRuns((state) => state.update);
  const [pending, setPending] = useState<"explain" | "setup" | null>(null);
  const failed = useCallback(() => {
    setPending(null);
    showSetupError();
  }, []);
  if (!empty || run.sent || run.target !== null) return children;

  async function explain() {
    setPending("explain");
    try {
      await useChatStore.getState().send(EXPLAIN_FACTORIES, agentId, undefined, {
        pinnedConversationId: sessionId,
        external: true,
      });
    } finally {
      setPending(null);
    }
  }

  return (
    <section aria-label="Lead greeting" className="flex flex-col items-center gap-4 text-center">
      <p className="text-ui">Hi, I’m your Lead. How can I help?</p>
      <div className="flex flex-wrap justify-center gap-2">
        <Button
          variant="outline"
          className="h-auto min-h-10 max-w-full whitespace-normal"
          disabled={pending !== null}
          onClick={() => void explain()}
        >
          {EXPLAIN_FACTORIES}
        </Button>
        {betaAvailable && (
          <Button
            className="h-auto min-h-10 max-w-full whitespace-normal"
            disabled={pending !== null}
            loading={pending === "setup"}
            onClick={() => setPending("setup")}
          >
            Help me set up my team
          </Button>
        )}
      </div>
      {pending === "setup" && betaAvailable && (
        <SetupCommand
          sessionId={sessionId}
          brief={run.brief}
          onSent={() => update(projectId, { sent: true, brief: "" })}
          onFailed={failed}
        />
      )}
    </section>
  );
}

function showSetupError() {
  toast.error(`Couldn’t send /${SETUP_PROJECT_SKILL} to the Lead. Try again.`);
}

/**
 * "Set up my project", above the board or atop the Lead's chat, shown where
 * `useSetupPromptVisible` allows: it opens the Lead's chat, starting the Lead first when it
 * has no session, and sends `/setup-project` there as if the owner typed it.
 * `FactorySetupProjectSender` does the sending.
 */
export function FactorySetupProject({
  projectId,
  placement,
}: {
  projectId: string;
  placement: "board" | "chat";
}) {
  const leadSession = useFactoryLeadSession();
  const starting = useFactoryLeadStart(projectId).starting;
  const update = useSetupRuns((state) => state.update);
  const navigate = useNavigate();
  const [search] = useSearchParams();

  async function setUp() {
    // The Lead request waits out the read and start below, and yields to a panel the viewer
    // opens meanwhile; both then name the session that fresh read or start returns.
    void navigate(`?${projectOpenLeadSearch(search)}`);
    try {
      update(projectId, { target: (await leadSession.mutateAsync(projectId)).session_id });
    } catch (error) {
      // The Lead request also opens Team, unless the viewer moved on; its toast shares this id.
      const reason = error instanceof Error ? error.message : "The Lead couldn’t start.";
      toast.error(reason, { id: `project-lead-request-${projectId}` });
    }
  }

  return (
    <section
      aria-label="Set up this project"
      className={cn(
        "flex flex-wrap items-center gap-3 rounded-lg border bg-card",
        placement === "board" ? "mx-4 mb-3 px-4 py-3" : "px-3 py-2",
      )}
    >
      <p className="min-w-0 flex-1 text-sm text-pretty text-muted-foreground">
        The Lead can draft this project’s goals and scope, and set up its team, with you.
      </p>
      {/* Spins until the command is queued, when `useSetupPromptVisible` hides this. */}
      <Button size="sm" loading={starting} onClick={() => void setUp()}>
        Set up my project
      </Button>
    </section>
  );
}

/** Sends a setup run's command once a click names its Lead session; mounted once per board. */
export function FactorySetupProjectSender({ projectId }: { projectId: string }) {
  const { target, brief } = useSetupRun(projectId);
  const update = useSetupRuns((state) => state.update);
  const sent = useCallback(
    () => update(projectId, { target: null, sent: true, brief: "" }),
    [projectId, update],
  );
  // The brief stays, so the owner's retry sends it again.
  const failed = useCallback(() => {
    update(projectId, { target: null });
    showSetupError();
  }, [projectId, update]);
  return target === null ? null : (
    <SetupCommand key={target} sessionId={target} brief={brief} onSent={sent} onFailed={failed} />
  );
}

/**
 * Sends `/setup-project`, followed by *brief* when there is one, to *sessionId* the way its
 * chat's composer sends typed text: a skill invocation when the session offers the skill,
 * otherwise the text itself, in the skill syntax of the session's native terminal, which runs
 * it as its own command. A session or catalog that can't be read fails.
 */
function SetupCommand({
  sessionId,
  brief,
  onSent,
  onFailed,
}: {
  sessionId: string;
  brief: string;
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
  const skillCommand = nativeSkillCommand(
    nativeCodingAgentForSession(session)?.harness,
    SETUP_PROJECT_SKILL,
  );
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
    const command = brief ? `${skillCommand} ${brief}` : skillCommand;
    void (offered
      ? chat.sendSlashCommand(SETUP_PROJECT_SKILL, brief, agentId, options)
      : // Not the composer's own message, so its retry state and restored draft stay as they are.
        chat.send(command, agentId, undefined, { ...options, external: true }));
    onSent();
  }, [
    agentId,
    brief,
    offered,
    onFailed,
    onSent,
    sessionId,
    skillCommand,
    skillsStatus,
    unreadable,
  ]);
  return null;
}
