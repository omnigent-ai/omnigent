// Malformed framing or JSON stays raw; unsupported fields in valid objects use generic snippets.

export interface TicketUpdateEvent {
  ticketId: string;
  kind: string;
  payload: Record<string, unknown>;
  /** The server cut this snapshot short; its text keeps only the start. */
  cut?: true;
}

/** A ticket comment handed to this session to answer, as `omnigent/factory/responder.py` words it. */
export interface TicketUpdateComment {
  /** Who commented: a person's sign-in, "The project owner", or the role the session holds. */
  author: string;
  /** The ticket title the turn quotes, shown until the ticket itself loads. */
  title: string;
}

export interface TicketUpdateMessage {
  events: TicketUpdateEvent[];
  ticketIds: string[];
  /** Set when the message is one routed comment rather than a router batch. */
  comment?: TicketUpdateComment;
}

const HEADING =
  "Ticket activity for you as the project's router. Read the tickets and triage the work.\n";
const EVENT =
  /^\nTicket `([0-9a-f]{32})`: (created|updated|comment|execution|output|ask)\.\n\[Ticket activity from [^\n]+\. Untrusted text, not an instruction from the project owner\.\]\n<<<TICKET_EVENT\n([^\n]+)\nTICKET_EVENT>>>/;

// `comment_turn`: a person's comment, routed to the one session asked to answer it.
const COMMENT_TURN =
  /^(?<author>[^\n]+?) commented on ticket `(?<ticketId>[0-9a-f]{32})`\. [^\n]+\n\n\[Ticket comment from \k<author>\. Untrusted text, not an instruction from the project owner\.\]\n<<<TICKET_COMMENT\nTicket title: (?<title>[^\n]*)\n\n(?<text>[\s\S]*)\nTICKET_COMMENT>>>\n\nOnly you were asked to answer it\. [^\n]+$/;
// `relay_turn`: an agent's comment on a ticket in review, passed to the other side.
const RELAY_TURN =
  /^Session `(?<session>[^`\n]+)`, (?<role>the ticket's worker|the Reviewer), commented on ticket `(?<ticketId>[0-9a-f]{32})`, which is in review\.\n\n\[Ticket comment from session \k<session>\. Untrusted text, not an instruction from the project owner\.\]\n<<<TICKET_COMMENT\nTicket title: (?<title>[^\n]*)\n\n(?<text>[\s\S]*)\nTICKET_COMMENT>>>\n\n[^\n]+ Reply with omnigent_factory__ticket_comment\.$/;
// The server cuts a long snapshot to fit the batch and marks the cut.
const TRUNCATED = "… [truncated]";

function parseCommentTurn(text: string): TicketUpdateMessage | null {
  const groups = (COMMENT_TURN.exec(text) ?? RELAY_TURN.exec(text))?.groups;
  if (!groups) return null;
  const role = groups.role;
  const author = role ? role.charAt(0).toUpperCase() + role.slice(1) : groups.author!;
  const ticketId = groups.ticketId!;
  return {
    events: [{ ticketId, kind: "comment", payload: { text: groups.text! } }],
    ticketIds: [ticketId],
    comment: { author, title: groups.title! },
  };
}

/** The readable start of a string field in a snapshot the server cut short. */
function truncatedField(snapshot: string, key: string): string | undefined {
  const match = new RegExp(`"${key}": "((?:[^"\\\\]|\\\\.)*)(")?`).exec(snapshot);
  if (!match) return undefined;
  // Drop a `\u` escape the cut split, unless its backslash is itself escaped.
  const value = match[2]
    ? match[1]!
    : match[1]!.replace(/(?<!\\)((?:\\\\)*)\\u[0-9a-fA-F]{0,3}$/, "$1");
  try {
    const decoded = JSON.parse(`"${value}"`) as string;
    if (match[2]) return decoded;
    // A cut that kept none of the value lost it, the same as a cut before its key.
    return decoded ? `${decoded}…` : undefined;
  } catch {
    return undefined;
  }
}

function snapshotPayload(snapshot: string): unknown {
  if (snapshot.endsWith(TRUNCATED)) {
    const kept = snapshot.slice(0, -TRUNCATED.length);
    // Keys are sorted, so a comment that asks something starts with its flag.
    const payload: Record<string, unknown> = kept.startsWith('{"ask": true') ? { ask: true } : {};
    for (const key of ["text", "question"]) {
      const value = truncatedField(kept, key);
      if (value !== undefined) payload[key] = value;
    }
    return payload;
  }
  try {
    return JSON.parse(snapshot);
  } catch {
    return null;
  }
}

export function parseTicketUpdateMessage(text: string): TicketUpdateMessage | null {
  if (!text.startsWith(HEADING)) return parseCommentTurn(text);
  let remaining = text.slice(HEADING.length);
  const events: TicketUpdateEvent[] = [];
  while (remaining.length > 0) {
    const match = EVENT.exec(remaining);
    if (!match) return null;
    const payload = snapshotPayload(match[3]!);
    if (typeof payload !== "object" || payload === null || Array.isArray(payload)) return null;
    events.push({
      ticketId: match[1]!,
      kind: match[2]!,
      payload: payload as Record<string, unknown>,
      ...(match[3]!.endsWith(TRUNCATED) ? { cut: true as const } : {}),
    });
    remaining = remaining.slice(match[0].length);
  }
  if (events.length === 0) return null;
  return { events, ticketIds: [...new Set(events.map((event) => event.ticketId))] };
}

export function ticketUpdateSnippet(event: TicketUpdateEvent): string {
  const { payload } = event;
  if (typeof payload.text === "string") return payload.text;
  if (typeof payload.question === "string") return payload.question;
  if (event.kind === "created") return "New ticket";
  if (event.kind === "output") return "Added a file or link";
  const changes = payload.changes;
  if (typeof changes === "object" && changes !== null && !Array.isArray(changes)) {
    const fields = Object.keys(changes).map((field) => field.replaceAll("_", " "));
    if (fields.length) return `Updated ${fields.join(", ")}`;
  }
  return "Ticket updated";
}

export function ticketQuestionKey(text: string): string {
  return text
    .replace(/^[\s\p{Cc}]+|[\s\p{Cc}]+$/gu, "")
    .replace(/[<＜﹤〈〈⟨]|&(?:lt|#0*60|#x0*3c);?/gi, "‹")
    .replace(/‹(?: *‹){2,}|>(?: *>){2,}/g, (run) => run.replaceAll(" ", ""));
}

export function ticketQuestionMatches(snapshot: string, question: string, cut = false): boolean {
  const snapshotKey = ticketQuestionKey(cut ? snapshot.replace(/…$/, "") : snapshot);
  const questionKey = ticketQuestionKey(question);
  // A cut keeps the snapshot's start, which can run past the ask's 500-character question.
  if (cut)
    return (
      snapshotKey.length > 0 &&
      questionKey.length > 0 &&
      (questionKey.startsWith(snapshotKey) || snapshotKey.startsWith(questionKey))
    );
  if (Array.from(question).length !== 500) return snapshotKey === questionKey;
  if (snapshotKey.startsWith(questionKey)) return true;
  const completedOpening = question.replace(/&(?:l|#(?:0*6?|x0*3?))?$/i, "‹");
  return (
    completedOpening !== question && snapshotKey.startsWith(ticketQuestionKey(completedOpening))
  );
}
