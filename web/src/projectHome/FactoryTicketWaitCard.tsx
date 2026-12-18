import { useId, useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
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
  return <span className="whitespace-pre-wrap wrap-anywhere">{parts}</span>;
}

/** A ticket's recorded wait, without inferring whether its named dependencies are still live. */
export function FactoryTicketWaitCard({
  projectId,
  labels,
}: {
  projectId: string;
  labels: readonly TicketLabel[];
}) {
  const [expandedWait, setExpandedWait] = useState<string | null>(null);
  const contentId = useId();
  const wait = recordedTicketWait(labels);
  if (!wait) return null;
  const preview = wait.split(/\r?\n/)[0]!.replace(/^(.{120}\S*)\s[\s\S]*$/, "$1");
  const more = preview !== wait;
  const expanded = expandedWait === wait;
  return (
    <section
      aria-label="Recorded wait"
      data-testid="factory-ticket-recorded-wait"
      className="flex min-w-0 flex-col items-start gap-1 text-sm text-muted-foreground"
    >
      <p id={contentId}>
        Waiting: <RecordedWaitText projectId={projectId} text={expanded ? wait : preview} />
        {more && !expanded && "…"}
      </p>
      {more && (
        <Button
          type="button"
          variant="link"
          size="xs"
          className="h-auto px-0 text-muted-foreground hover:text-foreground"
          aria-controls={contentId}
          aria-expanded={expanded}
          onClick={() => setExpandedWait(expanded ? null : wait)}
        >
          {expanded ? "Show less" : "Show more"}
        </Button>
      )}
    </section>
  );
}
