// The status area's one ask-the-agent action: it hands the PR's problems to the session's
// agent by filling the session's chat composer, where the sender trims the message and sends
// it. It shows only where that composer is the PR's own session's: the chat on screen, or
// the session's own grid cell.

import { Button } from "@/components/ui/button";
import { toast } from "sonner";
import {
  composerTargetOf,
  ENABLED_COMPOSER_INPUT_SELECTOR,
  type ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import { insertComposerText } from "@/lib/composerText";
import { useActiveConversationId } from "@/hooks/useActiveConversationId";
import { useCanEdit } from "@/hooks/usePermissions";
import { useSession } from "@/hooks/useSession";
import { pullRequestReviewStatus } from "@/shell/pullRequestListModel";
import { pullRequestAgentAskMessage, type PullRequestAgentAsk } from "@/shell/pullRequestAgentAsk";
import type { PullRequest } from "@/newPullRequestPage/hooks/usePullRequests";

/** The PR whose problems the message names. */
type PullRequestAskAgentPr = Pick<
  PullRequest,
  "url" | "state" | "base_ref" | "merge_state_status" | "review_decision" | "reviewers" | "checks"
>;

/** The last enabled composer input in `scope` — the draft's tail, after any reply quotes. */
function tailComposerTarget(scope: ParentNode): ComposerTextTarget | null {
  const inputs = [...scope.querySelectorAll(ENABLED_COMPOSER_INPUT_SELECTOR)].reverse();
  return inputs.map(composerTargetOf).find((target) => target?.isConnected) ?? null;
}

/** `sessionId`'s chat as seen from `from`: in a grid only its own cell's, never another
 *  session's; elsewhere the chat on screen, when that is this session's. */
function sessionChat(from: Element, sessionId: string, onScreen: boolean): Element | null {
  const cell = from.closest("[data-grid-session]");
  if (!cell) return onScreen ? document.querySelector("[data-chat-surface]") : null;
  if (cell.getAttribute("data-grid-session") !== sessionId) return null;
  return cell.querySelector("[data-chat-surface]") ?? cell;
}

/** Adds `text` after the draft in `chat`'s composer and focuses it. */
function appendToComposer(chat: Element | null, text: string): boolean {
  const target = chat && tailComposerTarget(chat);
  if (!target) return false;
  const end = target.value.length;
  const gap = end === 0 || /\s$/.test(target.value) ? "" : "\n";
  if (!insertComposerText(target, `${gap}${text}`, end, end, { separateUndo: true })) return false;
  target.focus();
  return true;
}

/** One ask-the-agent action for every problem `pr` has, or none with no problem. */
export function PullRequestAskAgent({
  conversationId,
  pr,
  unresolvedCount,
}: {
  conversationId: string;
  pr: PullRequestAskAgentPr;
  /** Unresolved review conversations, where the page's threads read knows the count. */
  unresolvedCount?: number;
}) {
  // A grid route names no session: the panel sits in its own session's cell. A chat
  // route names the session on screen, which must be this PR's for the insert to land.
  const onScreen = useActiveConversationId();
  const { session } = useSession(conversationId);
  const canSend = useCanEdit(conversationId);
  const ask: PullRequestAgentAsk = {
    url: pr.url,
    checks: pr.checks.failing > 0 ? pr.checks : undefined,
    mergeStateStatus: pr.merge_state_status,
    baseRef: pr.base_ref,
    unresolvedConversations: unresolvedCount,
    changesRequested:
      pullRequestReviewStatus(pr.reviewers, pr.review_decision) === "changes_requested",
  };
  const message =
    pr.state === "OPEN" &&
    canSend &&
    session?.archived !== true &&
    (onScreen === undefined || onScreen === conversationId)
      ? pullRequestAgentAskMessage(ask)
      : null;
  if (!message) return null;
  const handOver = (from: Element) => {
    const chat = sessionChat(from, conversationId, onScreen === conversationId);
    // A maximized page covers the chat, so say where the message went.
    if (appendToComposer(chat, message)) toast.success("Added to the chat. Review it, then send.");
    else toast.error("Couldn’t add the message to this session’s chat");
  };
  return (
    <Button variant="outline" size="sm" onClick={(event) => handOver(event.currentTarget)}>
      Ask agent to fix
    </Button>
  );
}
