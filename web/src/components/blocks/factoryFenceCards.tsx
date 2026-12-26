// The cards a Factory role's reply can show through fenced blocks (`web/src/lib/factoryFences.ts`).

import type { ReactNode } from "react";
import { type FactoryFence, parseFactoryFence } from "@/lib/factoryFences";
import { PinnedCardStub, usePinnedFence } from "./FactoryCardPins";
import { FactoryQuestionCard } from "./FactoryQuestionCard";
import { FactoryTeamCard } from "./FactoryTeamCard";
import { MandateProposalCard } from "./MandateProposalCard";
import { WorkRulesProposalCard } from "./WorkRulesProposalCard";

/**
 * The card for a Factory block in an assistant's reply, or `null` to keep any other block as
 * code. *fallback* is the block as code, for a card that finds nothing to show.
 */
export function renderFactoryFenceCard(
  language: string,
  code: string,
  fallback: ReactNode,
): ReactNode | null {
  const fence = parseFactoryFence(language, code);
  if (fence === null) return null;
  return <FactoryFenceCard fence={fence} fallback={fallback} />;
}

/** The block's card, or its stub while the chat pins the card at its end. */
function FactoryFenceCard({ fence, fallback }: { fence: FactoryFence; fallback: ReactNode }) {
  const pinned = usePinnedFence(fence);
  if (pinned !== null) return <PinnedCardStub kind={pinned} />;
  switch (fence.kind) {
    case "work-rules-proposal":
      return <WorkRulesProposalCard proposalId={fence.proposalId} fallback={fallback} />;
    case "mandate-proposal":
      return <MandateProposalCard proposalId={fence.proposalId} fallback={fallback} />;
    case "team":
      return <FactoryTeamCard fence={fence} fallback={fallback} />;
    case "question":
      return <FactoryQuestionCard fence={fence} fallback={fallback} />;
  }
}
