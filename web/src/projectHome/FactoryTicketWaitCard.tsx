import { Clock3Icon } from "lucide-react";
import type { ReactNode } from "react";
import type { TicketLabel } from "@/lib/factoryApi";
import { Link } from "@/lib/routing";

const WAITING_LABEL = "waiting";
const TICKET_REFERENCE = /\bT-([1-9][0-9]{0,14})\b/g;

/** The recorded wait label, when it contains visible text. */
export function recordedTicketWait(labels: readonly TicketLabel[]): string | null {
  const value = labels.find((label) => label.key === WAITING_LABEL)?.value;
  return value?.trim() ? value : null;
}

function RecordedWaitText({ projectId, text }: { projectId: string; text: string }) {
  const parts: ReactNode[] = [];
  let start = 0;
  for (const match of text.matchAll(TICKET_REFERENCE)) {
    const index = match.index;
    if (index > start) parts.push(text.slice(start, index));
    const reference = match[0];
    parts.push(
      <Link
        key={`${index}:${reference}`}
        to={`/projects/${encodeURIComponent(projectId)}/T-${match[1]}`}
        className="font-medium underline decoration-border underline-offset-2 hover:decoration-foreground"
      >
        {reference}
      </Link>,
    );
    start = index + reference.length;
  }
  if (start < text.length) parts.push(text.slice(start));
  return <p className="text-sm whitespace-pre-wrap wrap-anywhere">{parts}</p>;
}

/** A ticket's recorded wait, without inferring whether its named dependencies are still live. */
export function FactoryTicketWaitCard({
  projectId,
  labels,
}: {
  projectId: string;
  labels: readonly TicketLabel[];
}) {
  const wait = recordedTicketWait(labels);
  if (!wait) return null;
  return (
    <section
      aria-label="Recorded wait"
      data-testid="factory-ticket-recorded-wait"
      className="flex flex-col gap-1.5 rounded-lg border border-border bg-muted/40 p-3"
    >
      <p className="flex items-start gap-2 text-sm font-semibold">
        <Clock3Icon aria-hidden className="mt-0.5 size-4 shrink-0" />
        Recorded wait
      </p>
      <RecordedWaitText projectId={projectId} text={wait} />
    </section>
  );
}
