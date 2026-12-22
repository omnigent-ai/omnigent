// One-line trays that peek above the composer, tucked behind the top of the surface below:
// the workspace bar on the session page, or the composer card in a side chat.
import { MessageCircleQuestionMarkIcon } from "lucide-react";
import type { ReactNode } from "react";

/**
 * Bottom padding keeps the line above the overlap; the opaque surface keeps the tint from
 * bleeding through the surface below.
 */
export function ComposerTray({
  icon,
  title,
  children,
  "data-testid": testId,
}: {
  icon: ReactNode;
  /** The whole line, for a long one the tray truncates. */
  title?: string;
  children: ReactNode;
  "data-testid": string;
}) {
  return (
    <div
      data-testid={testId}
      className="composer-subagent-surface mx-3 -mb-4 flex items-center gap-1.5 rounded-t-2xl px-4 pb-5.5 pt-1.5 text-sm text-brand-accent"
    >
      {icon}
      {/* truncate so a long line never wraps the tray to two rows */}
      <span className="min-w-0 truncate" title={title}>
        {children}
      </span>
    </div>
  );
}

/** The question the Lead's newest reply ends on, while the owner hasn't answered it. */
export function FactoryQuestionTray({ question }: { question: string }) {
  return (
    <ComposerTray
      data-testid="composer-factory-question-tray"
      icon={<MessageCircleQuestionMarkIcon className="size-3.5 shrink-0" aria-hidden="true" />}
      title={`The Lead asked a question: ${question}`}
    >
      The Lead asked a question: <strong className="font-semibold">{question}</strong>
    </ComposerTray>
  );
}
