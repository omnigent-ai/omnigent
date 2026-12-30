// Questions agents left in the viewer's Inbox, seen from the sessions that asked them.
import type { Conversation } from "@/hooks/useConversations";
import type { Suggestion } from "@/lib/proactiveInbox";

/** The open questions, newest first, optionally only the ones *sessionId* asked. */
export function openQuestions(items: readonly Suggestion[], sessionId?: string): Suggestion[] {
  return items.filter(
    (item) =>
      item.kind === "decision" && (sessionId === undefined || item.sourceSessionId === sessionId),
  );
}

/** Sessions that wait for an answer, once per question, in a form equal lists share. */
export function askingSessionsKey(items: readonly Suggestion[]): string {
  return openQuestions(items)
    .map((item) => item.sourceSessionId)
    .sort()
    .join(",");
}

/** *rows* with how many questions each session of *key* left open. */
export function withOpenQuestions(rows: Conversation[], key: string): Conversation[] {
  if (key === "") return rows;
  const counts = new Map<string, number>();
  for (const id of key.split(",")) counts.set(id, (counts.get(id) ?? 0) + 1);
  return rows.map((row) => {
    const count = counts.get(row.id);
    return count === undefined ? row : { ...row, open_question_count: count };
  });
}
