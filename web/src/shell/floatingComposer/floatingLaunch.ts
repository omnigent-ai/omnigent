// How the floating New Agent panel launches a session: open it in a main window with a note that
// shows its first message, then post that message itself. A main window only shows the note.
import {
  floatingComposerBridge,
  type FloatingComposerBridge,
  type FloatingLaunchNote,
  type FloatingLaunchNoteEvent,
} from "@/lib/nativeBridge";
import { randomUUID } from "@/lib/randomUUID";
import { ApiError, fetchSessionItemsPage, postEvent } from "@/lib/sessionsApi";
import { sendVerdictFromServer } from "@/lib/userInputDelivery";
import { conversationIdFromPath } from "@/lib/warmSessionSwitch";
import type { FloatingLaunchRequest } from "@/shell/composerPresentation";
import { uploadFileBlocks, useChatStore } from "@/store/chatStore";
import { setLaunchNote, withdrawLaunchNote, type LaunchNote } from "@/store/launchNotes";

/** The panel's next state: an error to show, and whether to start a fresh composer. */
export interface LaunchOutcome {
  error: string | null;
  freshComposer: boolean;
}

type Delivery = "delivered" | "failed" | "unknown";

export const SEND_FAILED_ERROR =
  "The new agent didn't get your message. Your prompt is still here; its session is in the sidebar.";
export const SEND_UNKNOWN_ERROR =
  "Couldn't confirm the new agent got your message. Check its session before sending it again.";
export const OPEN_FAILED_ERROR =
  "Your agent started, but Omnigent couldn't show it. Find it in the sidebar.";

/** The most a launch's attachments may total; the shell checks the same cap. */
export const LAUNCH_MESSAGE_MAX_BYTES = 25 * 1024 * 1024;

/**
 * Open the launched session in a main window with the note, then post the first message. The
 * panel always posts it, so the window never sends it. Never rejects: the session already exists,
 * so every failure becomes the panel's error.
 */
export async function launchFromPanel(request: FloatingLaunchRequest): Promise<LaunchOutcome> {
  const bridge = floatingComposerBridge();
  const stableId = randomUUID().replace(/-/g, "");
  // Only a shell that can settle a note gets one; an older shell would hold it forever.
  const note =
    request.inputAccepted || bridge?.settleLaunchNote === undefined
      ? null
      : await launchNoteFor(request, stableId);
  const opened = await Promise.resolve()
    .then(() => bridge?.openInMainWindow(`/c/${request.sessionId}`, null, note))
    .catch(() => null);
  const delivery: Delivery = request.inputAccepted
    ? "delivered"
    : await deliverFirstMessage(request, stableId).catch(() => "unknown" as const);
  // A message that didn't go through must not leave its note behind; one that did is settled.
  if (delivery === "delivered") {
    if (note !== null)
      reportLaunchNote((shell) => shell.settleLaunchNote?.(request.sessionId, stableId));
  } else {
    reportLaunchNote((shell) => shell.withdrawLaunchNote?.(request.sessionId, stableId));
  }
  if (delivery === "failed") return { error: SEND_FAILED_ERROR, freshComposer: false };
  if (delivery === "unknown") return { error: SEND_UNKNOWN_ERROR, freshComposer: false };
  return { error: opened?.ok ? null : OPEN_FAILED_ERROR, freshComposer: true };
}

/**
 * The note a main window shows for a launch, or null when there is nothing to show. A skill launch
 * has no note: its committed copy doesn't carry the note's id. Attachments past the cap are
 * refused before any bytes are read.
 */
async function launchNoteFor(
  request: FloatingLaunchRequest,
  stableId: string,
): Promise<FloatingLaunchNote | null> {
  if (request.skill || (!request.text.trim() && !request.files?.length)) return null;
  const files = request.files ?? [];
  if (files.reduce((total, file) => total + file.size, 0) > LAUNCH_MESSAGE_MAX_BYTES) return null;
  try {
    return {
      sessionId: request.sessionId,
      stableId,
      text: request.text,
      files: await Promise.all(
        files.map(async (file) => ({
          name: file.name,
          type: file.type,
          bytes: new Uint8Array(await file.arrayBuffer()),
        })),
      ),
    };
  } catch (err) {
    console.warn("[floatingComposer] couldn't prepare a launch's note:", err);
    return null;
  }
}

/** Reports a launch's note to its window. An older shell has no such call, so it's a no-op there. */
function reportLaunchNote(report: (shell: FloatingComposerBridge) => void): void {
  try {
    const shell = floatingComposerBridge();
    if (shell !== undefined) report(shell);
  } catch (err) {
    console.warn("[floatingComposer] couldn't report a launch's note:", err);
  }
}

/**
 * Whether this page's URL names the session. The shell shows a launch's note before it opens the
 * route, so the page is on the session once the route commits.
 */
function routedTo(sessionId: string): boolean {
  // The desktop shell hosts the standalone app, whose routes aren't rebased.
  return conversationIdFromPath(window.location.pathname, (path) => path) === sessionId;
}

/** Launch notes the shell sent this window for a route it hasn't opened yet, by path. */
const heldLaunchNotes = new Map<string, FloatingLaunchNote>();

/**
 * Takes a launch note event from the shell. A note shows at once when this page is on its session,
 * or waits for the route the shell opens next. A withdrawal removes it from either place.
 */
export function receiveLaunchNote(event: FloatingLaunchNoteEvent): void {
  if (event.kind === "show") {
    const { note } = event;
    if (routedTo(note.sessionId)) showNote(note);
    else heldLaunchNotes.set(`/c/${note.sessionId}`, note);
    return;
  }
  const path = `/c/${event.sessionId}`;
  if (heldLaunchNotes.get(path)?.stableId === event.stableId) heldLaunchNotes.delete(path);
  withdrawLaunchNote(event.sessionId, event.stableId);
}

/**
 * Shows the note held for a path the shell is about to open, so the page's first commit on that
 * session already has its message. Called synchronously, just before the route.
 */
export function showHeldLaunchNote(path: string): void {
  const note = heldLaunchNotes.get(path);
  if (note === undefined) return;
  heldLaunchNotes.delete(path);
  showNote(note);
}

function showNote(note: FloatingLaunchNote): void {
  void useChatStore.getState().switchTo(note.sessionId);
  setLaunchNote(note.sessionId, {
    stableId: note.stableId,
    text: note.text,
    files: note.files.map(({ name, type, bytes }) => new File([bytes], name, { type })),
  } satisfies LaunchNote);
}

/** Posts the launch's message, and reports what became of it. */
async function deliverFirstMessage(
  { sessionId, text, skill, files }: FloatingLaunchRequest,
  stableId: string,
): Promise<Delivery> {
  let fileBlocks;
  try {
    fileBlocks = skill ? [] : await uploadFileBlocks(sessionId, files ?? []);
  } catch {
    return "failed"; // Nothing was posted.
  }
  try {
    // No `holdWhenHostOffline`: the panel can't resend later, so an offline host's failure
    // is recorded in the session, where its window shows it.
    const response = await postEvent(
      sessionId,
      skill
        ? {
            type: "slash_command",
            data: { kind: "skill", name: skill.name, arguments: skill.args, stable_id: stableId },
          }
        : {
            type: "message",
            data: {
              role: "user",
              content: [
                ...fileBlocks,
                ...(text.trim() ? [{ type: "input_text" as const, text }] : []),
              ],
              stable_id: stableId,
            },
          },
    );
    return response.denied ? "failed" : "delivered";
  } catch (error) {
    // As the chat composer judges a send: a coded answer refused it; anything else may have run.
    if (error instanceof ApiError && error.code !== null) return "failed";
    return deliveryFromServer(sessionId, stableId);
  }
}

/**
 * What became of a message whose post got no clear answer. Only a recorded refusal proves it
 * failed, and only a stored message the runner didn't refuse proves it arrived; a native
 * runner takes a message before its transcript stores it, so a missing one proves nothing.
 */
async function deliveryFromServer(sessionId: string, stableId: string): Promise<Delivery> {
  const verdict = await sendVerdictFromServer(sessionId, stableId);
  if (verdict === "refused") return "failed";
  if (verdict === null) return "unknown";
  const page = await fetchSessionItemsPage(sessionId).catch(() => null);
  return page?.items.some((item) => item.id === stableId) ? "delivered" : "unknown";
}
