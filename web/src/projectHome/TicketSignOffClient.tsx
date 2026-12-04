import { TriangleAlertIcon } from "lucide-react";

/** The app a person's sign-off came from, as the server recorded it on the event. */
export interface SignOffClientRecord {
  labels: string[];
  client: "board" | "cli" | "unknown";
}

const SELF_REPORTED = "Apps name themselves, so this is a hint, not proof.";

/** The sign-off record on an activity event's payload, if it has a valid one. */
export function signOffClientRecord(payload: Record<string, unknown>): SignOffClientRecord | null {
  const record = payload.sign_off;
  if (!record || typeof record !== "object") return null;
  const { labels, client } = record as Record<string, unknown>;
  if (!Array.isArray(labels) || !labels.length) return null;
  const names = labels.filter((label): label is string => typeof label === "string");
  if (!names.length) return null;
  return {
    labels: names,
    client: client === "board" || client === "cli" ? client : "unknown",
  };
}

/**
 * Which app sent a sign-off on the ticket's activity: quiet for the board and the
 * command-line tool, a warning chip for any other app.
 */
export function TicketSignOffClient({ payload }: { payload: Record<string, unknown> }) {
  const record = signOffClientRecord(payload);
  if (!record) return null;
  const labels = record.labels.join(", ");
  if (record.client === "unknown")
    return (
      <span
        title={`Not sent from the board or the command-line tool. ${SELF_REPORTED}`}
        className="ml-2 inline-flex w-fit items-center gap-1 rounded-full bg-amber-100 px-2 align-middle text-xs leading-5 font-medium text-amber-900 dark:bg-amber-950 dark:text-amber-200"
      >
        <TriangleAlertIcon aria-hidden className="size-3 shrink-0" />
        {labels} from an unknown app
      </span>
    );
  return (
    <span title={SELF_REPORTED}>
      {" "}
      · {labels} from {record.client === "board" ? "the board" : "the command line"}
    </span>
  );
}
