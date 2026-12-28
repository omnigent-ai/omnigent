import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { toast } from "sonner";
import { create } from "zustand";
import { Button } from "@/components/ui/button";
import {
  useConversationEntryState,
  useConversationEntryValue,
} from "@/hooks/useConversationEntryState";
import { useSession } from "@/hooks/useSession";
import { useSkills } from "@/hooks/useSkills";
import type { ProjectIdentity } from "@/lib/factoryApi";
import { nativeSkillCommand } from "@/lib/harnessSetup";
import { isNativeTerminalSession, nativeCodingAgentForSession } from "@/lib/nativeCodingAgents";
import { cn } from "@/lib/utils";
import { useNavigate, useSearchParams } from "@/lib/routing";
import {
  ensureConversationStreamed,
  useChatStore,
  type ConversationState,
} from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { hasCommittedUserMessage } from "@/store/launchNotes";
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

/** How long a click waits for the Lead's session and skills, and then for its chat to show it. */
export const SETUP_SEND_WAIT_MS = 30_000;

interface SetupRun {
  /** The Lead session the command is going to, while it hasn't gone yet. */
  target: string | null;
  /** The Lead session the command went to; its chat shows it starting until it shows the command. */
  sentTo: string | null;
  /** The command went out, so the prompt has done its job for this page session. */
  sent: boolean;
  /** The owner's brief, the text sent after the command, "" for none; its chat showing it clears it. */
  brief: string;
  /** The Lead session the command last went to; the run lasts while it's the Lead's live one. */
  sessionId: string | null;
}

const IDLE_RUN: SetupRun = { target: null, sentTo: null, sent: false, brief: "", sessionId: null };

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

/** Whether a chat shows its owner's message, still sending or sent. */
function showsOwnerMessage(state: ConversationState): boolean {
  return state.pendingUserMessages.length > 0 || hasCommittedUserMessage(state.blocks);
}

/**
 * Whether a setup command for *sessionId* is queued, or went out and that chat doesn't show it
 * yet. The command showing there, or a failed send, ends this.
 */
export function useSetupCommandPending(projectId: string, sessionId: string | null): boolean {
  const target = useSetupRuns((state) => state.runs[projectId]?.target ?? null);
  const sentTo = useSetupRuns((state) => state.runs[projectId]?.sentTo ?? null);
  const shown = useConversationEntryValue(sessionId, showsOwnerMessage);
  return sessionId !== null && (target === sessionId || (sentTo === sessionId && !shown));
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

/** Where a project's setup stands, for the board's setup and mandate prompts. */
export interface SetupPromptState {
  /** Whether setup is visible, hidden, or still waiting for its roster or proposal count. */
  visible: boolean | undefined;
  /**
   * Whether a run queued or sent this page session hasn't ended: there's no mandate or waiting
   * proposal yet, and its session is still the Lead's live one. A reload forgets the run.
   */
  underway: boolean;
}

/** Whether setup shows and whether a run is underway, from the run, roster and proposal count. */
export function useSetupPrompt(
  projectId: string,
  mandate: string | undefined,
  eligible: boolean,
): SetupPromptState {
  const { data, lead } = useFactoryLead(projectId, eligible);
  const run = useSetupRun(projectId);
  // Until the proposals are read, one may already be waiting, so the prompt holds back.
  const proposals = usePendingMandateProposalsState(projectId, eligible, eligible);
  const noProposal = proposals.known && proposals.count === 0;
  const canShow = eligible && !run.sent && run.target === null;
  // A failed send clears both, so only a run still queued or sent names a session.
  const runSession = run.target ?? (run.sent ? run.sessionId : null);
  // A roster not read yet can't show the session ended; older servers omit its live summary.
  const underway =
    eligible &&
    runSession !== null &&
    (mandate ?? "").trim() === "" &&
    !(proposals.known && proposals.count > 0) &&
    (data === undefined ||
      (lead?.active_session_id === runSession && lead.active_session !== null));
  // A roster that hasn't loaded, or failed to, can't show that setup is hidden.
  if (canShow && (!proposals.known || (noProposal && data === undefined)))
    return { visible: undefined, underway };
  return { visible: canShow && noProposal && projectNeedsSetup(mandate, data?.data), underway };
}

/**
 * Whether the roster shows setup done and no setup is queued or underway on this page. A hidden
 * prompt isn't enough: it also hides while setup is queued or sent.
 */
export function useSetupKnownComplete(
  projectId: string,
  mandate: string | undefined,
  eligible: boolean,
): boolean {
  const { data } = useFactoryLead(projectId, eligible);
  const run = useSetupRun(projectId);
  return (
    eligible &&
    !run.sent &&
    run.target === null &&
    data !== undefined &&
    !projectNeedsSetup(mandate, data.data)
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
  const brief = run.brief;
  // A send the runner never got brings the greeting back, with its brief for the retry.
  const failed = useCallback(() => {
    setPending(null);
    update(projectId, { sent: false, brief });
    showSetupError();
  }, [brief, projectId, update]);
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
          onSent={() => update(projectId, { sent: true, brief: "", sessionId })}
          onFailed={failed}
          onUnconfirmed={showUnconfirmedError}
        />
      )}
    </section>
  );
}

function showSetupError() {
  toast.error(`Couldn’t send /${SETUP_PROJECT_SKILL} to the Lead. Try again.`);
}

/** A failed send that may have run the command offers no retry: its reason and what to do. */
function showUnconfirmedError(reason: string) {
  const sentence = reason.trim().replace(/[.!?…]?$/, ".");
  const nextStep = `If the Lead doesn’t reply soon, send /${SETUP_PROJECT_SKILL} in its chat.`;
  toast.error(`Couldn’t confirm the Lead got /${SETUP_PROJECT_SKILL}.`, {
    description: sentence === "." ? nextStep : `${sentence} ${nextStep}`,
  });
}

/**
 * "Set up my project", above the board or atop the Lead's chat, shown where
 * `useSetupPrompt` allows: it opens the Lead's chat, starting the Lead first when it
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
    <section aria-label="Set up this project" className={setupNoticeClassName(placement)}>
      <p className={SETUP_NOTICE_TEXT_CLASS}>
        The Lead can draft this project’s goals and scope, and set up its team, with you.
      </p>
      {/* Spins until the command is queued, when `useSetupPrompt` hides this. */}
      <Button size="sm" loading={starting} onClick={() => void setUp()}>
        Set up my project
      </Button>
    </section>
  );
}

/** The board's line in place of its setup and mandate prompts while a setup run is underway. */
export function FactorySetupUnderway() {
  return (
    <section aria-label="Project setup" className={setupNoticeClassName("board")}>
      <p className={SETUP_NOTICE_TEXT_CLASS}>Setup in progress in the Lead’s chat.</p>
    </section>
  );
}

/** The setup prompt's frame, which the line shown while setup runs shares. */
function setupNoticeClassName(placement: "board" | "chat"): string {
  return cn(
    "flex flex-wrap items-center gap-3 rounded-lg border bg-card",
    placement === "board" ? "mx-4 mb-3 px-4 py-3" : "px-3 py-2",
  );
}

const SETUP_NOTICE_TEXT_CLASS = "min-w-0 flex-1 text-sm text-pretty text-muted-foreground";

/** Sends a setup run's command once a click names its Lead session; mounted once per board. */
export function FactorySetupProjectSender({ projectId }: { projectId: string }) {
  const { target, sentTo, brief } = useSetupRun(projectId);
  const update = useSetupRuns((state) => state.update);
  const sent = useCallback(
    () => update(projectId, { target: null, sentTo: target, sent: true, sessionId: target }),
    [projectId, target, update],
  );
  // The brief stays, or comes back after a refused send, so the owner's retry sends it again.
  const failed = useCallback(() => {
    update(projectId, { target: null, sentTo: null, sent: false, brief });
    showSetupError();
  }, [brief, projectId, update]);
  // A command that may have run offers no retry, so its chat just stops waiting, keeping the brief.
  const unconfirmed = useCallback(
    (reason: string) => {
      update(projectId, { sentTo: null });
      showUnconfirmedError(reason);
    },
    [projectId, update],
  );
  const shown = useConversationEntryValue(sentTo, showsOwnerMessage);
  useEffect(() => {
    if (sentTo === null) return;
    if (shown) {
      update(projectId, { sentTo: null, brief: "" });
      return;
    }
    const timer = window.setTimeout(() => update(projectId, { sentTo: null }), SETUP_SEND_WAIT_MS);
    return () => window.clearTimeout(timer);
  }, [projectId, sentTo, shown, update]);
  return target === null ? null : (
    <SetupCommand
      key={target}
      sessionId={target}
      brief={brief}
      onSent={sent}
      onFailed={failed}
      onUnconfirmed={unconfirmed}
    />
  );
}

/**
 * Sends `/setup-project`, followed by *brief* when there is one, to *sessionId* the way its
 * chat's composer sends typed text: a skill invocation when the session offers the skill,
 * otherwise the text itself, in the skill syntax of the session's native terminal, which runs
 * it as its own command. A session or catalog that can't be read fails, and so does a send the
 * runner is known never to have got or that policy denies.
 */
function SetupCommand({
  sessionId,
  brief,
  onSent,
  onFailed,
  onUnconfirmed,
}: {
  sessionId: string;
  brief: string;
  onSent: () => void;
  onFailed: () => void;
  onUnconfirmed: (reason: string) => void;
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
    }, SETUP_SEND_WAIT_MS);
    return () => window.clearTimeout(timer);
  }, [onFailed]);
  // Unmounted before sending, the run keeps its target, so the next sender sends it instead.
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const started = useRef(false);
  useEffect(() => {
    if (started.current || dispatched.current) return;
    if (unreadable) {
      dispatched.current = true;
      onFailed();
      return;
    }
    if (agentId === null || skillsStatus === "loading") return;
    started.current = true;
    const command = brief ? `${skillCommand} ${brief}` : skillCommand;
    async function dispatch(agent: string) {
      // The chat's own echo shows the command only in a chat that's already live.
      if (!conversationRegistry.has(sessionId)) {
        await ensureConversationStreamed(sessionId).catch(() => undefined);
      }
      if (dispatched.current || !mounted.current) return;
      dispatched.current = true;
      const chat = useChatStore.getState();
      const options = { pinnedConversationId: sessionId };
      // Only a send the runner never got can be tried again; any other may have run the command.
      const outcome: { error: { reason: string; refused: boolean } | null } = { error: null };
      // A command policy denies never ran, so it ends the run as a refused send does.
      const onDenied = () => {
        outcome.error = { reason: "", refused: true };
      };
      const onError = (reason: string, refused?: boolean) => {
        outcome.error = { reason, refused: refused === true };
      };
      const sending = offered
        ? chat.sendSlashCommand(SETUP_PROJECT_SKILL, brief, agent, {
            ...options,
            onError,
            onDenied,
          })
        : // Not the composer's own message, so its retry state and restored draft stay as they are.
          chat.send(command, agent, undefined, { ...options, external: true, onError, onDenied });
      onSent();
      await sending.catch(() => undefined);
      if (outcome.error?.refused) onFailed();
      else if (outcome.error) onUnconfirmed(outcome.error.reason);
    }
    void dispatch(agentId);
  }, [
    agentId,
    brief,
    offered,
    onFailed,
    onSent,
    onUnconfirmed,
    sessionId,
    skillCommand,
    skillsStatus,
    unreadable,
  ]);
  return null;
}
