// The question a Lead's `factory-question` block renders as: the question, and the answer the
// Lead suggests. The composer's tray (`FactoryQuestionTray`) shows the open one too.
import { MessageCircleQuestionMarkIcon } from "lucide-react";
import type { ReactNode } from "react";
import { useScopedConversationId } from "@/components/chat/conversationScope";
import { useSession } from "@/hooks/useSession";
import type { QuestionFence } from "@/lib/factoryFences";
import { cn } from "@/lib/utils";
import { useFactoryFeature } from "@/projectHome/useFactoryProject";
import { useIsFactoryLeadSession } from "@/projectHome/useFactorySessionRole";
import { TOOL_SURFACE_WIDTH_CLASS } from "./toolSurface";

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
  return isLead ? <FactoryQuestionCardView fence={fence} /> : fallback;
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
        <p className="m-0 pl-5 text-muted-foreground">
          <span className="font-medium text-foreground">Suggested answer:</span> {fence.suggestion}
        </p>
      )}
    </section>
  );
}
