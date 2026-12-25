// The question a Lead's `factory-question` block renders as: the question, and the answer the
// Lead suggests. While the composer's tray (`FactoryQuestionTray`) shows the open one, its card
// is a stub.
import { MessageCircleQuestionMarkIcon } from "lucide-react";
import { type ReactNode, useContext } from "react";
import { useScopedConversationId } from "@/components/chat/conversationScope";
import { isSlashCommandText } from "@/components/SlashCommandMenu";
import { useSession } from "@/hooks/useSession";
import type { QuestionFence } from "@/lib/factoryFences";
import {
  FactoryReplyItemContext,
  FactoryReplyTextContext,
  useFactoryQuestionAnswer,
} from "@/lib/factoryQuestionAnswer";
import { cn } from "@/lib/utils";
import { useFactoryFeature } from "@/projectHome/useFactoryProject";
import { useIsFactoryLeadSession } from "@/projectHome/useFactorySessionRole";
import { PinnedCardStub } from "./FactoryCardPins";
import { TOOL_SURFACE_WIDTH_CLASS } from "./toolSurface";

/**
 * A suggestion shaped like a `/` or `!` command has no one-click send: the composer's own send
 * knows how to run, refuse or show a command.
 */
export const readsAsCommand = (text: string) =>
  isSlashCommandText(text) || text.trimStart().startsWith("!");

/** The card for a question in the Lead's reply; with Factory off, or elsewhere, it stays code. */
export function FactoryQuestionCard({
  fence,
  fallback,
}: {
  fence: QuestionFence;
  fallback: ReactNode;
}) {
  const sessionId = useScopedConversationId();
  // With Factory off, nothing is read and the block stays code.
  const { session } = useSession(useFactoryFeature() ? sessionId : null);
  const isLead = useIsFactoryLeadSession(session);
  const answer = useFactoryQuestionAnswer(isLead ? sessionId : null);
  const replyItemId = useContext(FactoryReplyItemContext);
  const replyText = useContext(FactoryReplyTextContext);
  // The open question, while its composer offers to answer it: the block its reply ends on, in
  // that reply. The composer's tray shows it then, so the reply keeps only its name.
  const isOpen =
    answer !== undefined &&
    !answer.repeated &&
    answer.replyItemId === replyItemId &&
    answer.replyText === replyText &&
    answer.question === fence.question &&
    answer.suggestion === (fence.suggestion ?? null);
  if (!isLead) return fallback;
  return isOpen ? <PinnedCardStub kind="question" /> : <FactoryQuestionCardView fence={fence} />;
}

export function FactoryQuestionCardView({ fence }: { fence: Omit<QuestionFence, "kind"> }) {
  return (
    <section
      aria-label="Question"
      data-testid="factory-question-card"
      className={cn(
        "not-prose my-1 flex flex-col gap-1 rounded-md border border-border bg-muted/30 px-3 py-2 text-sm",
        TOOL_SURFACE_WIDTH_CLASS,
      )}
    >
      <div className="flex items-start gap-1.5">
        <MessageCircleQuestionMarkIcon
          className="mt-0.5 size-3.5 shrink-0 text-brand-accent"
          aria-hidden
        />
        <span className="min-w-0 font-medium">{fence.question}</span>
      </div>
      {fence.suggestion !== undefined && (
        <p className="m-0 min-w-0 pl-5 text-muted-foreground">
          <span className="font-medium text-foreground">Suggested answer:</span> {fence.suggestion}
        </p>
      )}
    </section>
  );
}
