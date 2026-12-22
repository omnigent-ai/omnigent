// The Factory cards a role's newest reply pins at the end of its chat, right above the composer:
// a waiting mandate proposal, then the team. The reply shows a one-line stub where each was.

import { useQuery } from "@tanstack/react-query";
import { ScrollTextIcon, UsersIcon } from "lucide-react";
import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useMemo,
  useState,
  useSyncExternalStore,
} from "react";
import { Message, MessageContent } from "@/components/ai-elements/message";
import type { AnyBlock } from "@/lib/blocks";
import { subscribeUnpinnedTeams, teamPinKey, unpinnedTeam, unpinTeam } from "@/lib/factoryCardPins";
import type { FactoryFence, TeamFence } from "@/lib/factoryFences";
import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
import { newestReplyItemFences } from "@/lib/factoryReply";
import { cn } from "@/lib/utils";
import { teamAccess } from "@/projectHome/FactoryTeamDialog";
import { useFactoryFeature } from "@/projectHome/useFactoryProject";
import { FactoryTeamCard, teamCardProject } from "./FactoryTeamCard";
import {
  MandateProposalCard,
  mandateProposalsQuery,
  ProposalCardMemoryContext,
  type ProposalCardMemory,
} from "./MandateProposalCard";
import { TOOL_SURFACE_WIDTH_CLASS } from "./toolSurface";
import { useFenceCardProject } from "./useFenceCardProject";

type PinnedCard =
  | { kind: "mandate-proposal"; itemId: string; proposalId: string }
  | { kind: "team"; itemId: string; fence: TeamFence; key: string };

/** The chat's pinned cards, the mandate proposal first. */
export interface FactoryCardPins {
  conversationId: string | null;
  cards: PinnedCard[];
}

const NO_PINS: FactoryCardPins = { conversationId: null, cards: [] };

/** The chat's pins, for its reply to show stubs for. Outside a pinning chat, there are none. */
const FactoryCardPinsContext = createContext<FactoryCardPins>(NO_PINS);

/** The reply text item a fenced block renders in, so a pinned card's own block shows its stub. */
export const FenceTextItemContext = createContext<string | null>(null);

/** Gives a chat's replies and pinned cards its *pins*, and one memory for their proposal cards. */
export function FactoryCardPinsProvider({
  pins,
  children,
}: {
  pins: FactoryCardPins;
  children: ReactNode;
}) {
  const [memory] = useState(() => new Map<string, ProposalCardMemory>());
  return (
    <FactoryCardPinsContext.Provider value={pins}>
      <ProposalCardMemoryContext.Provider value={memory}>
        {children}
      </ProposalCardMemoryContext.Provider>
    </FactoryCardPinsContext.Provider>
  );
}

/**
 * The cards *conversationId*'s newest reply pins, for the owner and Managers of a beta project:
 * each of its mandate proposals still waiting, then its last team unless the viewer unpinned
 * that team here. With Factory off, it reads nothing.
 */
export function useFactoryCardPins(
  blocks: readonly AnyBlock[],
  conversationId: string | null,
): FactoryCardPins {
  const featureOn = useFactoryFeature();
  const fences = useMemo(
    () => (featureOn && conversationId !== null ? newestReplyItemFences(blocks) : []),
    [featureOn, conversationId, blocks],
  );
  const project = useFenceCardProject(fences.length > 0 ? conversationId : null);
  const settings = project.settings.data;
  const pinning =
    project.projectId !== null &&
    settings?.enabled === true &&
    settings.beta_available === true &&
    teamAccess(project.owner, settings.permission_level).canManage
      ? project.projectId
      : null;
  const hasProposal = fences.some((entry) => entry.fence.kind === "mandate-proposal");
  const hasTeam = fences.some((entry) => entry.fence.kind === "team");
  const waiting = useQuery({
    ...mandateProposalsQuery(pinning),
    enabled: pinning !== null && hasProposal,
  });
  // A team pins only once its card can show: in a named project, with every role in its team.
  const teamProject = teamCardProject(project);
  const teamPinning =
    pinning !== null && hasTeam && teamProject !== null && teamProject !== "loading";
  const roster = useQuery({
    ...factoryIdentitiesOptions(pinning ?? ""),
    enabled: teamPinning,
  });
  // Only a chat that can pin a team listens for unpins, so others add no storage reads.
  const unpinScope = teamPinning ? conversationId : null;
  const subscribe = useCallback(
    (listener: () => void) => (unpinScope === null ? () => {} : subscribeUnpinnedTeams(listener)),
    [unpinScope],
  );
  const unpinned = useSyncExternalStore(
    subscribe,
    () => (unpinScope === null ? null : unpinnedTeam(unpinScope)),
    () => null,
  );

  const waitingItems = waiting.data?.items;
  const rosterIdentities = roster.data?.data;
  return useMemo(() => {
    if (pinning === null) return NO_PINS;
    const cards: PinnedCard[] = [];
    const waitingIds = new Set(waitingItems?.map((item) => item.id));
    let team: { itemId: string; fence: TeamFence } | null = null;
    for (const { itemId, fence } of fences) {
      if (fence.kind === "team") team = { itemId, fence };
      if (fence.kind !== "mandate-proposal" || !waitingIds.has(fence.proposalId)) continue;
      const { proposalId } = fence;
      if (cards.some((card) => card.kind === "mandate-proposal" && card.proposalId === proposalId))
        continue;
      cards.push({ kind: "mandate-proposal", itemId, proposalId });
    }
    const rosterIds = new Set(rosterIdentities?.map((identity) => identity.id));
    if (teamPinning && team !== null && team.fence.roles.every((role) => rosterIds.has(role.id))) {
      const key = teamPinKey(team.fence);
      if (key !== unpinned) cards.push({ kind: "team", ...team, key });
    }
    return cards.length === 0 ? NO_PINS : { conversationId, cards };
  }, [pinning, teamPinning, fences, waitingItems, rosterIdentities, unpinned, conversationId]);
}

/** The card that shows *fence*, in the reply text item *itemId*, above the composer instead. */
function pinnedCard(
  pins: FactoryCardPins,
  itemId: string | null,
  fence: FactoryFence,
): PinnedCard | undefined {
  if (itemId === null) return undefined;
  return pins.cards.find((card) => {
    if (card.itemId !== itemId) return false;
    if (card.kind === "mandate-proposal")
      return fence.kind === "mandate-proposal" && fence.proposalId === card.proposalId;
    return fence.kind === "team" && teamPinKey(fence) === card.key;
  });
}

/** The line a pinned card leaves in its reply: only the card's name. */
export function PinnedCardStub({ kind }: { kind: PinnedCard["kind"] }) {
  const Icon = kind === "team" ? UsersIcon : ScrollTextIcon;
  return (
    <div
      data-testid="pinned-card-stub"
      className={cn(
        "not-prose my-1 flex items-center gap-1.5 rounded-md border border-dashed border-border px-3 py-1.5 text-sm text-muted-foreground",
        TOOL_SURFACE_WIDTH_CLASS,
      )}
    >
      <Icon className="size-3.5 shrink-0" aria-hidden />
      {kind === "team" ? "Team" : "Mandate proposal"}
      <span className="sr-only">, pinned at the end of the chat</span>
    </div>
  );
}

/** The pinned cards, at the end of the chat's transcript; nothing while none are pinned. */
export function PinnedFactoryCards({ pins }: { pins: FactoryCardPins }) {
  const { conversationId, cards } = pins;
  if (cards.length === 0 || conversationId === null) return null;
  return (
    <Message from="assistant" className="max-w-full" data-testid="pinned-factory-cards">
      <MessageContent className="w-full gap-2">
        {cards.map((card) =>
          card.kind === "mandate-proposal" ? (
            <MandateProposalCard
              key={`proposal:${card.proposalId}`}
              proposalId={card.proposalId}
              fallback={null}
            />
          ) : (
            <FactoryTeamCard
              key="team"
              fence={card.fence}
              fallback={null}
              onUnpin={() => unpinTeam(conversationId, card.key)}
            />
          ),
        )}
      </MessageContent>
    </Message>
  );
}

/** The kind of card the chat pinned in the shown fenced block's place, or `null` if none. */
export function usePinnedFence(fence: FactoryFence): PinnedCard["kind"] | null {
  const pins = useContext(FactoryCardPinsContext);
  return pinnedCard(pins, useContext(FenceTextItemContext), fence)?.kind ?? null;
}
