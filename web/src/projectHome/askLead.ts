import { useMutation } from "@tanstack/react-query";
import { create } from "zustand";
import { skillInvocationPrefix } from "@/lib/harnessSetup";
import { isNativeTerminalSession } from "@/lib/nativeCodingAgents";
import { getSessionSlim, postEvent, sendUserMessage } from "@/lib/sessionsApi";
import { useNavigate, useSearchParams } from "@/lib/routing";
import { conversationRegistry } from "@/store/conversationRegistry";
import { projectOrchestratorPath, withoutProjectTool } from "./projectHomeNavigation";
import { useOwnersPendingSetup } from "./SetupProposalReview";
import { useProjectRecord } from "./useProjectAgentSession";

/** The built-in skill the Lead runs to interview the owner and set up the team. */
export const PROJECT_SETUP_SKILL = "project-setup";

/** What runs the setup skill in the Lead's harness, e.g. `/project-setup`, `$project-setup` on Codex. */
export function projectSetupCommand(harness: string | null | undefined): string {
  return `${skillInvocationPrefix(harness)}${PROJECT_SETUP_SKILL}`;
}

/** A staffing request in the person's own words, e.g. "someone to own deploys". */
export function leadHiringRequest(need: string): string {
  return `Help me staff this project: ${need.trim()}`;
}

/** Ways to start an empty Lead chat in *harness*; each fills the composer to send or finish. */
export function leadStarters(
  harness: string | null | undefined,
): readonly { label: string; text: string }[] {
  return [{ label: "Set up this project", text: projectSetupCommand(harness) }];
}

/** A setup request to a Lead: on its way, or accepted by the server. */
type ProjectSetupSend = "sending" | "accepted";

/** How long an accepted setup hides the prompts while the Lead chat shows nothing new. */
export const SETUP_ACCEPTED_HOLD_MS = 60_000;

/** Setup requests by Lead session, while the app is open; a failed send leaves none. */
const useProjectSetupSends = create<{ sends: Record<string, ProjectSetupSend> }>(() => ({
  sends: {},
}));

/** Stops the timer and chat watch holding each accepted setup. */
const holdReleases = new Map<string, () => void>();

function markProjectSetup(
  sessionId: string,
  send: ProjectSetupSend | null,
  release?: () => void,
): void {
  holdReleases.get(sessionId)?.();
  holdReleases.delete(sessionId);
  if (release) holdReleases.set(sessionId, release);
  useProjectSetupSends.setState(({ sends }) => {
    const others = Object.fromEntries(Object.entries(sends).filter(([id]) => id !== sessionId));
    return { sends: send === null ? others : { ...others, [sessionId]: send } };
  });
}

/** What the Lead chat shows live of failed sends: errors, denials and failed inputs. */
function leadChatFailureMarks(sessionId: string): number {
  const state = conversationRegistry.peek(sessionId)?.getState();
  if (state === undefined) return 0;
  // Errors loaded from history carry a server time; they're older than this request.
  const marks = state.blocks.filter(
    (block) =>
      (block.type === "error" || block.type === "policy_denied") &&
      block.ctx.createdAtS === undefined,
  );
  return marks.length + state.failedInputs.length;
}

/**
 * Holds the prompts back until the Lead opens its live setup, which then keeps them away
 * itself. They come back if the Lead chat shows the request failed, or after a minute.
 */
function holdAcceptedSetup(sessionId: string): void {
  const before = leadChatFailureMarks(sessionId);
  const timer = setTimeout(() => markProjectSetup(sessionId, null), SETUP_ACCEPTED_HOLD_MS);
  const unsubscribe = conversationRegistry.subscribe((changedId) => {
    if (changedId === sessionId && leadChatFailureMarks(sessionId) > before) {
      markProjectSetup(sessionId, null);
    }
  });
  markProjectSetup(sessionId, "accepted", () => {
    clearTimeout(timer);
    unsubscribe();
  });
}

/** The setup request this app sent the Lead *sessionId*, if any; prompts hide once accepted. */
function useProjectSetupSend(sessionId: string | null): ProjectSetupSend | null {
  return useProjectSetupSends(
    (state) => (sessionId === null ? null : state.sends[sessionId]) ?? null,
  );
}

/** Forgets every setup request, for tests. */
export function resetProjectSetupSends(): void {
  for (const release of holdReleases.values()) release();
  holdReleases.clear();
  useProjectSetupSends.setState({ sends: {} });
}

/**
 * Runs the setup skill in the Lead session *sessionId*, as its harness invokes skills: a
 * native terminal reads `/project-setup` itself; an in-process harness needs the event.
 */
export async function runProjectSetup(sessionId: string): Promise<void> {
  markProjectSetup(sessionId, "sending");
  try {
    const session = await getSessionSlim(sessionId);
    const sent = isNativeTerminalSession(session)
      ? await sendUserMessage(sessionId, projectSetupCommand(session.harness))
      : await postEvent(sessionId, {
          type: "slash_command",
          data: { kind: "skill", name: PROJECT_SETUP_SKILL, arguments: "" },
        });
    if (sent.denied) throw new Error("You can't message this project's Lead.");
  } catch (error) {
    // The prompts come back so the person can try again.
    markProjectSetup(sessionId, null);
    throw error;
  }
  // The Lead has it, though its chat may not show the message yet.
  holdAcceptedSetup(sessionId);
}

/**
 * Sends the project's Lead a message, then opens the Lead's chat beside the board.
 * `available` is false while the project loads or when the owner removed the Lead.
 */
export function useAskLead(projectId: string | null) {
  const navigate = useNavigate();
  const [search] = useSearchParams();
  const project = useProjectRecord(projectId).data;
  const leadSessionId = project?.lead_removed ? null : (project?.main_session_id ?? null);
  const openLead = () => {
    if (projectId) navigate(projectOrchestratorPath(projectId, withoutProjectTool(search)));
  };
  const send = async (text: string, sessionId: string) => {
    const sent = await sendUserMessage(sessionId, text);
    if (sent.denied) throw new Error("You can't message this project's Lead.");
  };
  const requireLead = (): string => {
    if (leadSessionId === null) throw new Error("The Lead isn't available right now.");
    return leadSessionId;
  };
  const ask = useMutation({
    mutationFn: async (text: string) => send(text, requireLead()),
    onSuccess: openLead,
  });
  const setUp = useMutation({
    mutationFn: async () => runProjectSetup(requireLead()),
    onSuccess: openLead,
  });
  const setupSend = useProjectSetupSend(leadSessionId);
  // A pending setup, even the Lead's empty one, means setup is already under way.
  const pendingSetup = useOwnersPendingSetup(projectId);
  return {
    available: leadSessionId !== null,
    /** Setting up the team is the owner's call, so only the owner sees the setup prompts. */
    owner: project !== undefined && project.shared !== true,
    /** A setup is under way, or the Lead accepted a request for one; the prompts step aside. */
    setupStarted: setupSend === "accepted" || pendingSetup !== null,
    /** A setup request is on its way from here or another setup button on screen. */
    setupSending: setUp.isPending || setupSend === "sending",
    ask,
    setUp,
  };
}
