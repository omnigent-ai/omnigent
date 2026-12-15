// Inline approval / option-picker card rendered when the server
// emits an MCP-shape `response.elicitation_request`.
//
// Render modes (decided in order):
//
//   - **ExitPlanMode plan review** — when the elicitation carries a
//     structured `exitPlanMode` payload (the PermissionRequest
//     endpoint stamps the full tool_input when the gated tool is
//     Claude's built-in ExitPlanMode). Renders the plan markdown
//     plus approve / approve-in-auto-mode / reject-with-feedback
//     actions — see `ExitPlanModeReview`.
//
//   - **AskUserQuestion form** — when the elicitation carries a
//     structured `askUserQuestion` payload (the PermissionRequest
//     endpoint stamps this when the gated tool is Claude's built-in
//     AskUserQuestion). Renders a multi-question form with radio
//     inputs for single-select, checkboxes for multi-select. Submit
//     posts the gathered answers as `content.answers`.
//
//   - **Option buttons** — when `requestedSchema` is
//     `{properties: {answer: {enum: [...]}}}`. Currently no
//     producer emits this for built-in AskUserQuestion, but the
//     branch is kept for future MCP-elicitation flows that ride
//     the same card.
//
//   - **Binary approve/reject** — everything else (policy ASK,
//     PermissionRequest for non-AskUserQuestion tools).
//
// Submit posts through `chatStore.submitApproval`, which:
//   1. optimistically flips the block to "responded" (instant UI),
//   2. calls `approve(targetSessionId, elicitationId, {action, content?})`
//      on `POST /v1/sessions/{id}/elicitations/{eid}/resolve`,
//   3. rolls back to "pending" on network error.

import type { ApprovalSendFailure } from "@/lib/approvalSendFailure";
import type { NativePermissionDelivery } from "@/lib/nativePermissionDelivery";
import { isClaudeMcpUrlConsent } from "@/lib/claudeMcpUrl";
import {
  type ComponentProps,
  createContext,
  Fragment,
  type ReactNode,
  useContext,
  useMemo,
} from "react";
import {
  CheckIcon,
  ChevronRightIcon,
  ClipboardListIcon,
  ClockIcon,
  ExternalLinkIcon,
  InfoIcon,
  MessageCircleQuestionMark,
  TerminalIcon,
  XIcon,
} from "lucide-react";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { KeyboardShortcutTooltip } from "@/components/KeyboardShortcut";
import {
  APPROVE_KEYS,
  DECLINE_KEYS,
  useApprovalPromptOnScreen,
  useApprovesOnHotkey,
} from "@/hooks/useApproveHotkey";
import { useDescendantSession } from "@/hooks/useChildSessions";
import {
  type AskUserQuestionPayload,
  askUserQuestionPayloadOf,
  exitPlanModePlan,
} from "@/lib/askUserQuestion";
import { askUserQuestionSignature } from "@/lib/askUserQuestionDrafts";
import { splitSentSessionMentions } from "@/lib/composerMentions";
import { isNativePolicyName, nativeCodingAgentForPolicyName } from "@/lib/nativeCodingAgents";
import {
  type BashCommandSubject,
  bashCommandOf,
  revealHiddenCharacters,
} from "@/lib/approvalSubject";
import { formatPreview } from "@/lib/previewFormat";
import type { RenderItem } from "@/lib/renderItems";
import { Link, useLocation } from "@/lib/routing";
import { WORKFLOW_QUESTION_PHASE } from "@/lib/sessionJournal";
import { sessionNavigationSearch } from "@/lib/sessionNavigation";
import { type FileEditDiff, getFileEditDiff } from "@/lib/toolEditDiff";
import type {
  AgyPermission,
  CodexPersistMode,
  FileEditRequest,
  RememberScope,
  ShellCommandApproval,
  ShellDeleteTarget,
} from "@/lib/types";
import { cn } from "@/lib/utils";
import { childPrimaryLabel } from "@/shell/subagentLabel";
import { useChatStore } from "@/store/chatStore";
import {
  ConversationScopeContext,
  useScopedConversationId,
} from "@/components/chat/conversationScope";
import { AskUserQuestionForm, type AskUserQuestionAnswers } from "./AskUserQuestionForm";
import { ElicitationMessage } from "./ElicitationMessage";
import { MOBILE_CHOICE_CLASS, MOBILE_CHOICE_LIST_CLASS } from "./mobileChoiceClasses";
import {
  type ElicitationAnswers,
  ElicitationSchemaForm,
  schemaFields,
} from "./ElicitationSchemaForm";
import { ExitPlanModeReview } from "./ExitPlanModeReview";
import { FileEditDiffView } from "./FileEditBody";
import { ToolValueView } from "./ToolValueView";
import { FilePathAwareMessageResponse, SessionMentionPill } from "./ChatMarkdown";

const AUTO_RESOLVED_DETAIL =
  "This request was answered outside this view, for example in the " +
  "agent's own terminal, another tab, or the approve page.";

const QUESTION_TITLES = [
  ["agy_", "Antigravity needs your input"],
  ["codex_", "Codex needs input"],
  ["cursor_", "Cursor has questions"],
  ["pi_", "Pi needs your input"],
  ["devin_", "Devin needs your input"],
] as const;

// A workflow question comes from whichever harness runs the workflow; its
// message names the task waiting on it.
/**
 * A submitted answer's text. Session tags show as the composer's session pills; every other
 * character stays as typed. Multi-select answers are each split, then joined.
 */
function SubmittedAnswer({ answer }: { answer: unknown }): ReactNode {
  const answers = Array.isArray(answer) ? answer : [answer];
  const nodes: ReactNode[] = [];
  for (const part of answers) {
    if (nodes.length > 0) nodes.push(", ");
    for (const piece of splitSentSessionMentions(String(part))) {
      nodes.push(
        typeof piece === "string" ? (
          piece
        ) : (
          <SessionMentionPill key={nodes.length} id={piece.id} isSubagent={piece.isSubagent}>
            {`@${piece.title}`}
          </SessionMentionPill>
        ),
      );
    }
  }
  return nodes;
}

function questionPromptTitle(policyName: string, phase: string, message: string): string {
  if (phase === WORKFLOW_QUESTION_PHASE && message) return message;
  const match = QUESTION_TITLES.find(
    ([prefix]) => policyName.startsWith(prefix) || phase.startsWith(prefix),
  );
  return match?.[1] ?? "Claude has questions";
}

/**
 * Extract the answer-option labels from an AskUserQuestion-shaped
 * ``requestedSchema``. Returns an empty array for any other schema.
 *
 * Currently unused for built-in AskUserQuestion (which routes
 * through PermissionRequest with a content_preview rather than a
 * structured schema), but kept for MCP-elicitation paths that may
 * emit this shape.
 */
function extractOptionLabels(schema: Record<string, unknown>, phase: string): string[] {
  const properties = schema.properties;
  if (!properties || typeof properties !== "object") return [];
  // Only when ``answer`` is the whole question. A schema pairing it with, say,
  // a required ``reason`` renders as buttons that submit the answer and drop
  // the reason the server said it needed; that shape belongs to the form.
  if (Object.keys(properties as Record<string, unknown>).length !== 1) return [];
  const answer = (properties as Record<string, unknown>).answer;
  if (!answer || typeof answer !== "object") return [];
  const required = schema.required;
  if (
    phase !== "ask_user_question" &&
    (!Array.isArray(required) || !required.includes("answer") || Object.hasOwn(answer, "default"))
  )
    return [];
  // Preserve server-supplied display labels in the schema form.
  if (Array.isArray((answer as Record<string, unknown>).enumNames)) return [];
  const enumValues = (answer as Record<string, unknown>).enum;
  if (!Array.isArray(enumValues)) return [];
  if (enumValues.some((value) => typeof value !== "string" || value.length === 0)) return [];
  return enumValues.filter((v): v is string => typeof v === "string" && v.length > 0);
}

/**
 * Verdict submitter — same signature as `chatStore.submitApproval`.
 * Injectable so surfaces outside the active chat (the Inbox page)
 * can route the verdict to the owning session themselves.
 */
export type SubmitApprovalFn = (
  elicitationId: string,
  action: "accept" | "decline" | "cancel",
  content?: Record<string, unknown>,
  meta?: Record<string, unknown>,
) => void;

/** Sub-agent session behind a prompt mirrored into an ancestor's view. */
export interface SubagentRequester {
  /** Sub-agent session that owns the prompt, e.g. ``"conv_child123"``. */
  sessionId: string;
  /** Session whose view shows the mirrored card, e.g. ``"conv_root"``. */
  ancestorSessionId: string;
}

/**
 * Names and links the sub-agent behind a mirrored prompt, so the card is not
 * read as a request from the session being viewed.
 */
/** A gated edit as a diff, with its full arguments on demand. */
function FileEditApproval({
  diff,
  toolInput,
}: {
  diff: FileEditDiff;
  toolInput: Record<string, unknown>;
}) {
  return (
    <div className="flex flex-col gap-2">
      {diff.replacesAll && (
        <p className="text-sm font-medium">
          Replaces every occurrence of the matched text; the diff shows one.
        </p>
      )}
      <FileEditDiffView diff={diff} />
      <Collapsible className="group text-sm">
        <CollapsibleTrigger className="flex cursor-pointer items-center gap-1 text-muted-foreground hover:text-foreground">
          <ChevronRightIcon className="size-3 transition-transform group-data-[state=open]:rotate-90" />
          Show request
        </CollapsibleTrigger>
        <CollapsibleContent className="pt-2">
          <ToolValueView value={toolInput} />
        </CollapsibleContent>
      </Collapsible>
    </div>
  );
}

// The narrow (touch) layout has no hover tooltip, so the label wraps there to show
// the whole rule; the wide layout keeps one line and relies on the tooltip.
const WRAP_IN_NARROW_LAYOUT_CLASS = "mobile-app:overflow-visible mobile-app:whitespace-normal";

// One-line "commands starting with <prefix>" button: a long prefix shrinks first
// and ends in an ellipsis; the full prefix stays in the title and accessible name.
function CommandPrefixButton({
  lead,
  prefix,
  trail,
  ...buttonProps
}: {
  lead: string;
  prefix: string;
  trail?: string;
} & Omit<ComponentProps<typeof Button>, "children" | "size" | "variant">) {
  // Flex items drop the spaces between them from the computed name.
  const name = [lead, prefix, trail].filter(Boolean).join(" ");
  const wordsClass = cn("truncate", WRAP_IN_NARROW_LAYOUT_CLASS);
  return (
    <Button
      size="sm"
      variant="outline"
      aria-label={name}
      {...buttonProps}
      className={cn("max-w-full", MOBILE_CHOICE_CLASS, buttonProps.className)}
    >
      <CheckIcon className="mr-1 size-3.5 shrink-0" />
      <span className="flex min-w-0 items-baseline gap-1 mobile-app:flex-wrap">
        <span className={wordsClass}>{lead}</span>
        <code
          className={cn(
            "min-w-0 shrink-[1000] truncate rounded bg-muted px-1 font-mono",
            WRAP_IN_NARROW_LAYOUT_CLASS,
            "mobile-app:break-all",
          )}
        >
          {prefix}
        </code>
        {trail && <span className={wordsClass}>{trail}</span>}
      </span>
    </Button>
  );
}

function SubagentRequesterLine({ sessionId, ancestorSessionId }: SubagentRequester) {
  const child = useDescendantSession(ancestorSessionId, sessionId);
  const search = sessionNavigationSearch(useLocation().search);
  const label = (child && childPrimaryLabel(child)) || null;
  const link = (
    <Link
      to={{ pathname: `/c/${sessionId}`, search }}
      componentId="approval.open_subagent"
      className="font-medium text-foreground"
    >
      {label ?? "sub-agent"}
    </Link>
  );
  return (
    <span data-testid="approval-card-requester" className="text-sm">
      {label ? <>Requested by sub-agent {link}</> : <>Requested by a {link}</>}
    </span>
  );
}

/**
 * Whether the viewer may answer the prompts in the chat below. A read-only viewer sees
 * "Waiting for an editor." instead of the answer controls.
 */
export const ApprovalAnswerableContext = createContext(true);

/** The command a shell prompt would run, with a note when the preview cut it short. */
function ShellCommandView({
  subject,
  preview,
}: {
  subject: BashCommandSubject;
  /** The request's preview text, shown when no command could be recovered from it. */
  preview: string;
}) {
  return (
    <div className="flex flex-col gap-2 text-sm">
      {subject.command && (
        <pre
          data-testid="approval-card-command"
          className="max-h-64 overflow-y-auto rounded bg-muted px-2 py-1 font-mono text-sm text-foreground whitespace-pre-wrap break-words"
        >
          {subject.command}
        </pre>
      )}
      {subject.commandTruncated && (
        <span data-testid="approval-card-command-truncated" className="text-muted-foreground">
          The command was cut off in the request, so its end isn&apos;t shown here.
        </span>
      )}
      <RequestFields fields={subject.fields} sandboxDisabled={subject.sandboxDisabled} />
      {subject.requestTruncated && (
        <>
          <span data-testid="approval-card-request-truncated" className="text-muted-foreground">
            The request was cut off. The text below is all of it that arrived.
          </span>
          {preview && (
            <pre
              data-testid="approval-card-request-text"
              className="max-h-64 overflow-y-auto rounded bg-muted px-2 py-1 font-mono text-sm text-foreground whitespace-pre-wrap break-words"
            >
              {preview}
            </pre>
          )}
        </>
      )}
    </div>
  );
}

/** A shell request's other arguments, with a warning when it turns the sandbox off. */
function RequestFields({
  fields,
  sandboxDisabled,
}: {
  fields: { name: string; value: string }[];
  sandboxDisabled: boolean;
}) {
  return (
    <>
      {sandboxDisabled && (
        <span data-testid="approval-card-sandbox-disabled" className="font-medium text-destructive">
          Runs outside the sandbox.
        </span>
      )}
      {fields.length > 0 && (
        <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1">
          {fields.map((field) => (
            <Fragment key={field.name}>
              <dt className="font-mono text-muted-foreground">
                {revealHiddenCharacters(field.name).text}
              </dt>
              <dd className="min-w-0 break-all">{revealHiddenCharacters(field.value).text}</dd>
            </Fragment>
          ))}
        </dl>
      )}
    </>
  );
}

/** A question and its options as plain text, for a viewer who can't answer it. */
function ReadOnlyQuestions({
  questions,
}: {
  questions: ComponentProps<typeof AskUserQuestionForm>["questions"];
}) {
  return (
    <div className="flex flex-col gap-3 text-sm" data-testid="approval-card-questions">
      {questions.map((question) => (
        <div key={question.question} className="flex flex-col gap-1">
          <span className="text-foreground">{question.question}</span>
          <ul className="flex flex-col gap-0.5 text-muted-foreground">
            {question.options.map((option) => (
              <li key={option.label}>
                {option.label}
                {option.description ? ` — ${option.description}` : ""}
              </li>
            ))}
          </ul>
        </div>
      ))}
    </div>
  );
}

/** The working directory a prompt's tool runs in. */
function WorkingDirectory({ cwd }: { cwd: string }) {
  return (
    <span className="text-sm" data-testid="approval-card-cwd">
      <span className="text-muted-foreground">cwd: </span>
      <code className="rounded bg-muted px-1 py-0.5 font-mono break-all">{cwd}</code>
    </span>
  );
}

const NO_REQUEST_FIELDS: { name: string; value: string }[] = [];
const NO_DELETE_TARGETS: ShellDeleteTarget[] = [];

/** The command with its risky statement marked; each part keeps hidden characters revealed. */
function CommandText({
  command,
  trigger,
}: {
  command: string;
  trigger: { start: number; end: number } | null;
}) {
  const parts = useMemo(() => {
    if (!trigger) return { before: revealHiddenCharacters(command), marked: null, after: null };
    // The server counts code points; slicing an array of them keeps surrogate pairs whole.
    const characters = Array.from(command);
    return {
      before: revealHiddenCharacters(characters.slice(0, trigger.start).join("")),
      marked: revealHiddenCharacters(characters.slice(trigger.start, trigger.end).join("")),
      after: revealHiddenCharacters(characters.slice(trigger.end).join("")),
    };
  }, [command, trigger]);
  const revealed = parts.before.revealed || !!parts.marked?.revealed || !!parts.after?.revealed;
  return (
    <>
      <pre
        data-testid="approval-card-command"
        className="max-h-64 overflow-auto rounded bg-muted px-2 py-1 font-mono text-sm text-foreground whitespace-pre-wrap"
      >
        {parts.before.text}
        {parts.marked && (
          <mark
            data-testid="approval-card-command-trigger"
            title="The statement that needs approval"
            className="rounded-sm bg-yellow-200 px-0.5 text-foreground dark:bg-yellow-500/30"
          >
            {parts.marked.text}
          </mark>
        )}
        {parts.after?.text}
      </pre>
      {revealed && (
        <span
          data-testid="approval-card-command-hidden-characters"
          className="text-sm font-medium text-destructive"
        >
          The command contains invisible or direction-changing characters, shown as ⟨U+…⟩.
        </span>
      )}
    </>
  );
}

/** The paths a command's `rm` statements delete, as the server resolved them. */
function DeleteTargets({ targets, omitted }: { targets: ShellDeleteTarget[]; omitted: number }) {
  if (targets.length === 0) return null;
  return (
    <div data-testid="approval-card-delete-targets" className="flex flex-col gap-0.5 text-sm">
      <span className="text-muted-foreground">Deletes:</span>
      <ul className="flex flex-col gap-0.5">
        {targets.map((target) => (
          <li key={`${target.resolved}:${target.path}`} className="min-w-0">
            <code className="rounded bg-muted px-1 py-0.5 font-mono break-all">
              {revealHiddenCharacters(target.path).text}
            </code>
            {!target.resolved && (
              <span className="text-muted-foreground"> (unresolved: depends on the shell)</span>
            )}
          </li>
        ))}
      </ul>
      {omitted > 0 && <span className="text-muted-foreground">…and {omitted} more</span>}
    </div>
  );
}

/**
 * The command layout shared by Codex command approvals, native Claude Bash prompts and policy
 * prompts on a shell command: the reason, the exact command with its risky statement marked,
 * the working directory, the paths it deletes and the agent's stated purpose. The purpose is the
 * agent's own unverified text, so it renders after the command as plain text in a separate,
 * labelled block: it can't pose as the reason or push the command out of view.
 */
function CommandApprovalDetails({
  reason,
  reasonLabel,
  command,
  cwd,
  purpose = null,
  fields = NO_REQUEST_FIELDS,
  sandboxDisabled = false,
  targets = NO_DELETE_TARGETS,
  targetsOmitted = 0,
  trigger = null,
}: {
  reason: string | null;
  /** Names the reason's source, e.g. "Policy", when it isn't the agent's own words. */
  reasonLabel?: string;
  command: string;
  cwd: string | null;
  purpose?: string | null;
  /** The call's other arguments, e.g. a timeout or workdir. */
  fields?: { name: string; value: string }[];
  sandboxDisabled?: boolean;
  targets?: ShellDeleteTarget[];
  targetsOmitted?: number;
  /** The risky statement's code-point offsets in `command`. */
  trigger?: { start: number; end: number } | null;
}) {
  return (
    <>
      {reason &&
        (reasonLabel ? (
          <span className="text-foreground whitespace-pre-line" data-testid="approval-card-reason">
            <span className="font-medium">{reasonLabel}: </span>
            {reason}
          </span>
        ) : (
          <span className="text-foreground">{reason}</span>
        ))}
      <CommandText command={command} trigger={trigger} />
      {cwd && (
        <span className="text-sm" data-testid="approval-card-cwd">
          cwd:{" "}
          <code className="rounded bg-muted px-1 py-0.5 font-mono break-all">
            {revealHiddenCharacters(cwd).text}
          </code>
        </span>
      )}
      <DeleteTargets targets={targets} omitted={targetsOmitted} />
      <RequestFields fields={fields} sandboxDisabled={sandboxDisabled} />
      {purpose && (
        <div
          data-testid="approval-card-agent-purpose"
          className="flex flex-col gap-0.5 rounded border border-dashed border-muted-foreground/40 px-2 py-1 text-sm"
        >
          <span className="text-xs text-muted-foreground">
            Agent&apos;s stated purpose (from the agent, not verified)
          </span>
          <span className="line-clamp-3 break-words italic text-muted-foreground">{purpose}</span>
        </div>
      )}
    </>
  );
}

/**
 * A shell command awaiting approval. A policy prompt labels its reason as the policy's; a native
 * prompt keeps the agent's own request line ("Claude wants to call **Bash**") above the command.
 */
function ShellApprovalDetails({
  approval,
  message,
  cwd,
}: {
  approval: ShellCommandApproval;
  message: string;
  /** The prompt's own cwd, used when the approval carries none. */
  cwd: string | null | undefined;
}) {
  const native = approval.source === "native";
  return (
    <>
      {native && message && <ElicitationMessage message={message} />}
      <CommandApprovalDetails
        reasonLabel={native ? undefined : "Policy"}
        reason={native ? null : message || null}
        command={approval.command}
        cwd={approval.cwd ?? cwd ?? null}
        purpose={approval.purpose}
        fields={approval.fields}
        sandboxDisabled={approval.sandboxDisabled}
        targets={approval.targets}
        targetsOmitted={approval.targetsOmitted}
        trigger={approval.trigger}
      />
    </>
  );
}

interface ApprovalCardProps {
  /** Shown in the open chat, where Esc declines it; not its copy in Inbox. */
  inChat?: boolean;
  /** Whether the viewer may answer; defaults to ApprovalAnswerableContext. */
  answerable?: boolean;
  /** The verdict the server didn't take, kept so the card can offer Retry. */
  sendFailure?: ApprovalSendFailure | null;
  nativeDelivery?: NativePermissionDelivery;
  elicitationId: string;
  message: string;
  phase: string;
  policyName: string;
  contentPreview: string;
  requestedSchema: Record<string, unknown>;
  /**
   * Standalone approval page URL when the elicitation uses URL mode.
   * When present, the pending card renders a link to the approval page
   * instead of inline approve/reject buttons.
   */
  url?: string | null;
  status: "pending" | "responded";
  response: {
    action: "accept" | "decline" | "cancel" | "auto_resolved";
    /** Why an `auto_resolved` card has no verdict; see `ElicitationBlock`. */
    reason?: "unanswered";
    content?: Record<string, unknown>;
    _meta?: Record<string, unknown>;
  } | null;
  /**
   * Structured AskUserQuestion payload — set when the server-side
   * PermissionRequest endpoint detected the gated tool is
   * AskUserQuestion. Carries the FULL question + options structure
   * (not truncated like `contentPreview`). Optional/null for
   * other elicitations.
   */
  askUserQuestion?: Record<string, unknown> | null;
  /**
   * Full ExitPlanMode tool_input (untruncated) — set when the
   * server-side PermissionRequest endpoint detected the gated tool
   * is ExitPlanMode. The card renders `plan` as markdown with
   * plan-review actions. Optional/null for other elicitations.
   */
  exitPlanMode?: Record<string, unknown> | null;
  /** The full file-edit tool call; when it describes a change, the card shows it as a diff. */
  fileEdit?: FileEditRequest | null;
  /** Working directory the gated tool runs in, when the producer sent one. */
  cwd?: string | null;
  /**
   * Structured Codex command approval details. When present, the
   * card renders command metadata instead of the raw JSON preview.
   */
  codexCommand?: {
    command: string;
    cwd: string | null;
    reason: string | null;
    execPolicyAmendment: string[] | null;
    requestFingerprint?: string | null;
  } | null;
  /**
   * Claude-native edit-tool prompts only: when true, the binary
   * approve/reject card also offers an "Accept & allow all edits"
   * button. Accepting through it asks the server to switch the
   * session into Claude Code's ``acceptEdits`` mode (the web
   * equivalent of the native shift+tab toggle). Absent/false for
   * every other elicitation, so the button never renders where the
   * mode switch would be a no-op.
   */
  allowAllEdits?: boolean;
  /**
   * Eligible Claude-native tool prompts: when true, the card offers an
   * "Approve & switch to auto mode" button — accept plus a session-scoped
   * ``setMode(auto)``, so Claude reviews this session's later permissions
   * automatically. Absent/false where the switch was never offered.
   */
  allowAutoMode?: boolean;
  /** Exact native directory scope offered for the rest of this session. */
  permissionDirectories?: string[];
  /**
   * Claude-native non-edit tool prompts only: when set, the binary
   * approve/reject card also offers an "Approve & don't ask again for
   * <host|tool>" button. Accepting through it asks the server to
   * install a session-scoped allow rule for the tool (scoped to
   * ``host`` for WebFetch, tool-wide otherwise) — the web equivalent
   * of Claude Code's native "don't ask again" permission option, so
   * same-scope calls stop re-prompting. Absent/null for every other
   * elicitation (edit tools take the ``allowAllEdits`` path instead).
   */
  rememberScope?: RememberScope | null;
  /** Codex-native MCP persistence scopes advertised by the request. */
  codexPersistModes?: CodexPersistMode[];
  /** Antigravity prompt details (see {@link AgyPermission}); null outside agy permission requests. */
  agyPermission?: AgyPermission | null;
  /** Policy prompt on a shell command; the card shows the command layout instead of raw JSON. */
  shellCommand?: ShellCommandApproval | null;
  /**
   * Verdict submitter override. Defaults to `chatStore.submitApproval`
   * (the in-chat path: optimistic block flip + resolve POST + rollback).
   * The Inbox page passes its own handler because its cards belong to
   * sessions other than the chat store's active one.
   */
  onSubmit?: SubmitApprovalFn;
  /** Set when the prompt was mirrored up from a sub-agent session. */
  requester?: SubagentRequester | null;
  /** Extra classes for the card container, e.g. to drop its border when embedded. */
  className?: string;
}

const EMPTY_CODEX_PERSIST_MODES: CodexPersistMode[] = [];

export function ApprovalCard({
  inChat = false,
  answerable: answerableProp,
  sendFailure = null,
  nativeDelivery,
  elicitationId,
  message,
  phase,
  policyName,
  contentPreview,
  requestedSchema,
  url,
  status,
  response,
  askUserQuestion,
  exitPlanMode,
  fileEdit,
  cwd,
  codexCommand,
  allowAllEdits,
  allowAutoMode,
  permissionDirectories,
  rememberScope,
  codexPersistModes = EMPTY_CODEX_PERSIST_MODES,
  agyPermission,
  shellCommand,
  onSubmit,
  requester,
  className,
}: ApprovalCardProps) {
  // Only the prompt that ⌘↵ and Esc act on names them on its buttons.
  const hotkeyTarget = useApprovesOnHotkey(elicitationId, status === "pending");
  useApprovalPromptOnScreen(elicitationId, inChat && status === "pending");
  const approveKeys = hotkeyTarget ? APPROVE_KEYS : undefined;
  const declineKeys = hotkeyTarget && inChat ? DECLINE_KEYS : undefined;
  // In a side-chat pane this resolves to the child id, so the verdict targets
  // the child's elicitation rather than the main conversation's. null (the main
  // transcript) leaves submitApproval on its active-conversation default.
  const scopedConversationId = useContext(ConversationScopeContext);
  const answerableFromContext = useContext(ApprovalAnswerableContext);
  const answerable = answerableProp ?? answerableFromContext;
  // A send the server refused as forbidden means the viewer can't answer either.
  const readOnly = !answerable || sendFailure?.reason === "forbidden";
  const submitVerdict: SubmitApprovalFn =
    onSubmit ??
    ((id, action, content, meta) => {
      const store = useChatStore.getState();
      // Keep the exact call shape for the main chat (no scope); pass the child
      // id only when scoped so a side-chat verdict targets the child.
      if (scopedConversationId) {
        void store.submitApproval(id, action, content, meta, scopedConversationId);
      } else if (meta === undefined) {
        void store.submitApproval(id, action, content);
      } else {
        void store.submitApproval(id, action, content, meta);
      }
    });
  const submit: SubmitApprovalFn = (...args) => {
    if (!nativeDelivery) return submitVerdict(...args);
    const [id, action, content, meta] = args;
    submitVerdict(id, action, content, {
      ...meta,
      native_delivery_attempt: nativeDelivery.attempt,
    });
  };
  const submitBinary = (action: "accept" | "decline") => {
    submit(elicitationId, action);
  };
  const submitOption = (label: string) => {
    submit(elicitationId, "accept", { answer: label });
  };
  const submitSchemaAnswers = (content: ElicitationAnswers) => {
    submit(elicitationId, "accept", content);
  };
  const submitAnswers = (answers: AskUserQuestionAnswers) => {
    // ``content`` is MCP's ``ElicitResult.content``: a flat
    // ``{[field]: scalar | string[]}`` map, where each AskUserQuestion
    // question text is one "field". Wrapping in a nested ``answers``
    // object would fail server-side schema validation (content values
    // must be str / int / float / bool / list[str] / null).
    submit(elicitationId, "accept", answers);
  };
  const submitExecPolicyAmendment = () => {
    submit(elicitationId, "accept", {
      remember: true,
      request_fingerprint: codexCommand?.requestFingerprint,
    });
  };
  const submitAutoMode = () => {
    submit(elicitationId, "accept", { allow_auto_mode: true });
  };
  const submitAllowAllEdits = () => {
    // Accept AND ask the server to switch the session's permission
    // mode. The server reads ``content.allow_all_edits`` and echoes a
    // ``setMode`` permission update back to the PermissionRequest
    // hook: ``acceptEdits`` for edit-tool prompts, ``auto`` when the
    // gated tool is ExitPlanMode (the plan card's "Yes, and use auto
    // mode" action — same flag, server picks the mode).
    submit(elicitationId, "accept", { allow_all_edits: true });
  };
  const submitRemember = () => {
    // Accept AND ask the server to install a session-scoped allow rule
    // so the same scope stops prompting. The server reads
    // ``content.remember`` and re-derives the rule scope (WebFetch
    // domain or tool-wide) from the gated tool itself — the client only
    // signals intent, never the rule — then echoes an ``addRules``
    // permission update back to the PermissionRequest hook.
    submit(elicitationId, "accept", { remember: true });
  };
  // Codex MCP and agy persist accepts share the `_meta.persist` verdict shape.
  const submitPersist = (mode: CodexPersistMode) => {
    submit(elicitationId, "accept", undefined, { persist: mode });
  };
  const submitPlanRejection = (feedback: string) => {
    // The typed feedback rides on `content.feedback`; the server
    // forwards it to Claude as the deny `message`, so Claude stays in
    // plan mode and revises toward it. Empty feedback → plain decline.
    const trimmed = feedback.trim();
    submit(elicitationId, "decline", trimmed ? { feedback: trimmed } : undefined);
  };

  // Mode detection. Prefer the server-stamped structured payload
  // (full, non-truncated); fall back to parsing the content_preview
  // JSON for backwards compatibility with elicitations published
  // before the structured field was added.
  const askPayload: AskUserQuestionPayload | null = useMemo(
    () => askUserQuestionPayloadOf({ askUserQuestion, contentPreview }),
    [askUserQuestion, contentPreview],
  );
  // Remount the question form when the same elicitation carries new questions.
  const askQuestionsKey = useMemo(
    () => (askPayload ? askUserQuestionSignature(askPayload.questions) : ""),
    [askPayload],
  );
  // ExitPlanMode plan review: the server stamps the full tool_input
  // as `exit_plan_mode`; a usable plan card needs the `plan` markdown
  // string. Anything else falls back to the binary card.
  const planMarkdown = exitPlanModePlan(exitPlanMode);
  const isExitPlanMode = planMarkdown !== null;
  const optionLabels = askPayload === null ? extractOptionLabels(requestedSchema, phase) : [];
  const isAskUserQuestion = askPayload !== null;
  const isMultiChoice = optionLabels.length > 0;
  // Any other schema that names fields: a free-form string, several
  // properties, an enum under a name other than ``answer``. These used to
  // fall through to Approve / Reject, which cannot answer them.
  const schemaFormFields =
    askPayload === null && !isMultiChoice ? schemaFields(requestedSchema) : [];
  const isSchemaForm = schemaFormFields.length > 0;
  const isCodexCommandApproval = codexCommand !== null && codexCommand !== undefined;
  // Codex's own card wins; a form or question prompt never carries a shell command.
  const shellApproval =
    !isCodexCommandApproval &&
    !isAskUserQuestion &&
    !isExitPlanMode &&
    !isMultiChoice &&
    !isSchemaForm
      ? (shellCommand ?? null)
      : null;
  const isCommandApproval = isCodexCommandApproval || shellApproval !== null;
  // External URL: the elicitation points to a third-party page (OAuth,
  // external MCP server, etc.) — show a link. Our own /approve/...
  // paths are handled inline with approve/reject buttons.
  const isExternalUrl = typeof url === "string" && url.length > 0 && !url.startsWith("/approve/");
  const isClaudeMcpUrl = isExternalUrl && isClaudeMcpUrlConsent(policyName, url);
  // What the header's "· <tag>" slot shows. Native bridges stamp a synthetic
  // `policy_name` (provenance, not a policy anyone wrote), so name the product
  // that asked — and show nothing when the stamp names no vendor. A real policy
  // name renders verbatim so users can tell which of their policies asked.
  const isNativePolicy = isNativePolicyName(policyName);
  const policyLabel = isNativePolicy
    ? (nativeCodingAgentForPolicyName(policyName)?.displayName ?? "")
    : policyName;
  // Native prompts also stamp a constant, internal-sounding phase
  // ("pre_tool_use", "codex_command_approval", ...). It carries no
  // information the card doesn't already show, so hide it for them.
  const showPhase = phase !== "" && !isNativePolicy;
  const askUserQuestionTitle = questionPromptTitle(policyName, phase, message);

  const fileEditDiff = useMemo(
    () => (fileEdit ? getFileEditDiff(fileEdit.toolName, fileEdit.toolInput) : null),
    [fileEdit],
  );
  // Hide the raw JSON preview for AskUserQuestion (the form already
  // renders the questions + options structurally) and for option-
  // button mode (the buttons render the choices). Codex command
  // approvals get a dedicated command render below, so showing the
  // transport JSON would expose unrelated ids and duplicate details.
  // A Bash prompt shows its command as text with real line breaks, not as the JSON preview.
  const bashCommand = useMemo(() => bashCommandOf(contentPreview), [contentPreview]);
  const formattedPreview =
    isAskUserQuestion ||
    isExitPlanMode ||
    isMultiChoice ||
    isSchemaForm ||
    isCommandApproval ||
    fileEditDiff !== null
      ? ""
      : formatPreview(contentPreview);
  const execPolicyAmendment =
    codexCommand?.execPolicyAmendment && codexCommand.execPolicyAmendment.length > 0
      ? codexCommand.execPolicyAmendment
      : null;
  const execPolicyPrefix = execPolicyAmendment ? JSON.stringify(execPolicyAmendment) : null;
  const acceptedWithExecPolicy =
    isCodexCommandApproval && response?.action === "accept" && response.content?.remember === true;
  const acceptedAllEdits = response?.content?.allow_all_edits === true;
  const acceptedAutoMode =
    response?.action === "accept" && response.content?.allow_auto_mode === true;
  const hasPermissionDirectories = Boolean(permissionDirectories?.length);
  const acceptedDirectories =
    hasPermissionDirectories &&
    response?.action === "accept" &&
    response.content?.allow_directories === true;
  const directoryScope = hasPermissionDirectories ? (
    <div className="flex flex-col gap-1 text-sm">
      <span>{acceptedDirectories ? "Allowed directories:" : "Requested directory access:"}</span>
      <ul className="flex flex-col gap-1">
        {permissionDirectories!.map((directory) => (
          <li key={directory}>
            <code className="font-mono whitespace-pre-wrap break-all">{directory}</code>
          </li>
        ))}
      </ul>
    </div>
  ) : null;
  const acceptedRemember = response?.content?.remember === true;
  const acceptedPersist = response?.["_meta"]?.persist;
  // Persistent "don't ask again" affordance: label by the WebFetch
  // domain when present, else the tool name. Drives the third binary
  // button and the responded-state pill.
  const rememberTarget = rememberScope ? (rememberScope.host ?? rememberScope.tool) : null;
  // Tooltip spelling out the scope — the tool-wide case (no host) is a
  // broad grant (every call to the tool), so make that explicit rather
  // than letting the short button label imply a narrower scope.
  const rememberTitle = rememberScope
    ? rememberScope.host
      ? `Won't ask again for ${rememberScope.host} for the rest of this session`
      : `Won't ask again for any ${rememberScope.tool} call for the rest of this session`
    : undefined;
  const binaryButtons = (
    <div className={cn("flex flex-wrap gap-2 pt-1", MOBILE_CHOICE_LIST_CLASS)}>
      <KeyboardShortcutTooltip label="Approve" keys={approveKeys}>
        <Button
          size="sm"
          className={MOBILE_CHOICE_CLASS}
          onClick={() => submitBinary("accept")}
          componentId="approval.approve"
        >
          <CheckIcon className="mr-1 size-3.5" />
          Approve
        </Button>
      </KeyboardShortcutTooltip>
      {agyPermission?.alwaysAllowPattern && (
        <>
          <CommandPrefixButton
            lead="Allow commands starting with"
            prefix={agyPermission.alwaysAllowPattern}
            trail="for this session"
            onClick={() => submitPersist("session")}
            title={`Ask Antigravity to allow commands starting with “${agyPermission.alwaysAllowPattern}” for this conversation`}
            data-testid="approval-card-agy-session-allow"
            componentId="approval.approve_session_agy"
          />
          <CommandPrefixButton
            lead="Always allow commands starting with"
            prefix={agyPermission.alwaysAllowPattern}
            onClick={() => submitPersist("always")}
            title={`Ask Antigravity to save a rule allowing commands starting with “${agyPermission.alwaysAllowPattern}” for this Omnigent session`}
            data-testid="approval-card-agy-always-allow"
            componentId="approval.approve_always_agy"
          />
        </>
      )}
      {codexPersistModes.includes("session") && (
        <Button
          size="sm"
          variant="outline"
          className={MOBILE_CHOICE_CLASS}
          onClick={() => submitPersist("session")}
          componentId="approval.approve_session"
        >
          <CheckIcon className="mr-1 size-3.5" />
          Approve for this session
        </Button>
      )}
      {codexPersistModes.includes("always") && (
        <Button
          size="sm"
          variant="outline"
          className={MOBILE_CHOICE_CLASS}
          onClick={() => submitPersist("always")}
          componentId="approval.approve_always"
        >
          <CheckIcon className="mr-1 size-3.5" />
          Always allow
        </Button>
      )}
      {hasPermissionDirectories && (
        <Button
          size="sm"
          variant="outline"
          className={cn("h-auto min-h-8 whitespace-normal text-left", MOBILE_CHOICE_CLASS)}
          onClick={() => submit(elicitationId, "accept", { allow_directories: true })}
          componentId="approval.approve_directories"
        >
          <CheckIcon className="mr-1 size-3.5 shrink-0" />
          Approve &amp; allow directories for this session
        </Button>
      )}
      {!hasPermissionDirectories && allowAutoMode && (
        <Button
          size="sm"
          variant="outline"
          className={MOBILE_CHOICE_CLASS}
          onClick={submitAutoMode}
          title="Approve this request and let Claude review future tool permissions automatically for this session"
          componentId="approval.approve_auto_mode"
        >
          <CheckIcon className="mr-1 size-3.5" />
          Approve &amp; switch to auto mode
        </Button>
      )}
      {!hasPermissionDirectories && allowAllEdits && (
        <Button
          size="sm"
          variant="outline"
          className={MOBILE_CHOICE_CLASS}
          onClick={submitAllowAllEdits}
          componentId="approval.approve_allow_edits"
        >
          <CheckIcon className="mr-1 size-3.5" />
          Accept & allow all edits
        </Button>
      )}
      {!hasPermissionDirectories && rememberTarget && (
        <Button
          size="sm"
          variant="outline"
          className={MOBILE_CHOICE_CLASS}
          onClick={submitRemember}
          title={rememberTitle}
          data-testid="approval-card-remember"
          componentId="approval.approve_remember"
        >
          <CheckIcon className="mr-1 size-3.5" />
          Approve &amp; don't ask again for {rememberTarget}
        </Button>
      )}
      <KeyboardShortcutTooltip label="Reject" keys={declineKeys}>
        <Button
          size="sm"
          variant="outline"
          className={cn(MOBILE_CHOICE_CLASS, "mobile-app:mt-2")}
          onClick={() => submitBinary("decline")}
          componentId="approval.reject"
        >
          <XIcon className="mr-1 size-3.5" />
          Reject
        </Button>
      </KeyboardShortcutTooltip>
    </div>
  );
  const codexCommandButtons = (
    <div
      className={cn("flex flex-wrap items-center gap-2 pt-1", MOBILE_CHOICE_LIST_CLASS)}
      data-testid="codex-command-actions"
    >
      <KeyboardShortcutTooltip label="Approve" keys={approveKeys}>
        <Button
          size="sm"
          className={MOBILE_CHOICE_CLASS}
          onClick={() => submitBinary("accept")}
          componentId="approval.approve_command"
        >
          <CheckIcon className="mr-1 size-3.5" />
          Approve
        </Button>
      </KeyboardShortcutTooltip>
      {execPolicyPrefix && codexCommand?.requestFingerprint && (
        <CommandPrefixButton
          lead="Approve and remember commands starting with"
          prefix={execPolicyPrefix}
          onClick={submitExecPolicyAmendment}
          title={`Approve and remember commands starting with ${execPolicyPrefix}`}
          componentId="approval.approve_command_remember"
        />
      )}
      <KeyboardShortcutTooltip label="Reject" keys={declineKeys}>
        <Button
          size="sm"
          variant="outline"
          className={cn(MOBILE_CHOICE_CLASS, "mobile-app:mt-2")}
          onClick={() => submitBinary("decline")}
        >
          <XIcon className="mr-1 size-3.5" />
          Reject
        </Button>
      </KeyboardShortcutTooltip>
    </div>
  );

  const requesterLine = requester ? <SubagentRequesterLine {...requester} /> : null;
  const retrySend = sendFailure
    ? () => submit(elicitationId, sendFailure.action, sendFailure.content, sendFailure.meta)
    : undefined;
  const waitingForEditor = (
    <span className="text-sm text-muted-foreground">Waiting for an editor.</span>
  );
  const sendFailureText =
    sendFailure?.reason === "offline" ? "Not sent. You're offline." : "Not sent. Couldn't send.";
  const sendFailureNotice =
    sendFailure && !readOnly ? (
      <div
        data-testid="approval-send-failure"
        className="flex flex-wrap items-center gap-2 text-sm text-destructive"
      >
        <span>{sendFailureText}</span>
        <Button size="sm" variant="outline" onClick={retrySend} componentId="approval.retry_send">
          Retry
        </Button>
      </div>
    ) : null;

  if (status === "pending" && nativeDelivery && nativeDelivery.state !== "ready") {
    const unconfirmed = nativeDelivery.state === "unconfirmed";
    return (
      <Alert
        data-testid="approval-card"
        data-state={nativeDelivery.state}
        className={cn("flex flex-col gap-2", className)}
      >
        <AlertTitle className="flex items-center gap-2 text-ui">
          <ClockIcon className="size-4 text-muted-foreground" />
          {unconfirmed ? "Approval delivery unconfirmed" : "Waiting for Kiro to confirm"}
        </AlertTitle>
        <AlertDescription className="flex flex-col gap-2 text-sm">
          {requesterLine}
          <span>
            {unconfirmed
              ? "Kiro hasn't confirmed your decision. The previous attempt may still be pending."
              : "This request stays pending until Kiro confirms your decision."}
          </span>
          {readOnly && <ElicitationMessage message={message} className="whitespace-pre-line" />}
          {formattedPreview && (
            <pre className="max-h-64 overflow-y-auto rounded bg-muted px-2 py-1 font-mono text-sm text-foreground whitespace-pre-wrap break-words">
              {formattedPreview}
            </pre>
          )}
          {fileEditDiff && fileEdit && (
            <FileEditApproval diff={fileEditDiff} toolInput={fileEdit.toolInput} />
          )}
          {sendFailure && !readOnly && (
            // The native retry below is the only retry control; it sends the same delivery again.
            <p data-testid="approval-send-failure" className="text-sm text-destructive">
              {sendFailureText}
            </p>
          )}
          {readOnly
            ? waitingForEditor
            : unconfirmed &&
              nativeDelivery.action && (
                <div className="flex flex-wrap gap-2">
                  <Button
                    size="sm"
                    onClick={() => submit(elicitationId, nativeDelivery.action!, undefined)}
                    componentId="approval.retry_delivery"
                  >
                    Retry sending {nativeDelivery.action === "accept" ? "approval" : "rejection"}
                  </Button>
                </div>
              )}
        </AlertDescription>
      </Alert>
    );
  }

  if (status === "responded" && response) {
    const autoResolved = response.action === "auto_resolved";
    const promptExpired = autoResolved && response.reason === "unanswered";
    const accepted = response.action === "accept";

    // Distinguish three responded sub-states:
    //   1. AskUserQuestion submitted → "Submitted" + summary
    //   2. Single option chosen → "Selected: <label>"
    //   3. Auto-resolved / generic accept / decline
    //
    // For AskUserQuestion the ``content`` IS the answers map
    // (flat ``{[question]: answer}``) — matches MCP's
    // ElicitResult.content shape.
    const submittedAnswers =
      isAskUserQuestion && response.content && Object.keys(response.content).length > 0
        ? response.content
        : null;
    const selectedAnswer =
      !isAskUserQuestion && response.content && typeof response.content.answer === "string"
        ? (response.content.answer as string)
        : null;
    // Plan rejections can carry the feedback the user typed into the
    // card; echo it on the responded pill so the chat shows WHY the
    // plan went back for revision.
    const planRejectionFeedback =
      isExitPlanMode &&
      response.action === "decline" &&
      typeof response.content?.feedback === "string" &&
      response.content.feedback
        ? response.content.feedback
        : null;

    let icon = <XIcon className="size-4 text-destructive" />;
    let label = isExitPlanMode ? "Plan rejected" : "Rejected";
    if (promptExpired) {
      // The server cleared the prompt because the hook stopped waiting
      // before anyone answered (a severed poll never re-parked, the ask
      // timed out). Nothing was decided, so say so and tell the user how
      // to get the agent moving again instead of implying an answer.
      icon = <ClockIcon className="size-4 text-muted-foreground" />;
      label = "Prompt expired";
    } else if (autoResolved) {
      // Verdict unknown here; explain the neutral pill.
      icon = (
        <Tooltip>
          <TooltipTrigger asChild>
            <span tabIndex={0} className="inline-flex" aria-label={AUTO_RESOLVED_DETAIL}>
              <InfoIcon className="size-4 text-muted-foreground" />
            </span>
          </TooltipTrigger>
          <TooltipContent className="max-w-72">{AUTO_RESOLVED_DETAIL}</TooltipContent>
        </Tooltip>
      );
      label = nativeDelivery ? "Resolved in Kiro" : "Resolved elsewhere";
    } else if (response.action === "cancel") {
      // Dismissed without deciding — neither approved nor rejected.
      icon = <InfoIcon className="size-4 text-muted-foreground" />;
      label = "Cancelled";
    } else if (submittedAnswers !== null) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Submitted";
    } else if (selectedAnswer !== null) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = `Selected: ${selectedAnswer}`;
    } else if (acceptedWithExecPolicy) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Approved and remembered";
    } else if (acceptedDirectories) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Approved · directory access for this session";
    } else if (acceptedAutoMode) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Approved · auto mode";
    } else if (acceptedAllEdits) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = isExitPlanMode ? "Plan approved · auto mode" : "Approved · auto-accepting edits";
    } else if (acceptedRemember) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = rememberTarget
        ? `Approved · won't ask again for ${rememberTarget}`
        : "Approved · won't ask again";
    } else if (
      phase === "agy_permission" &&
      (acceptedPersist === "session" || acceptedPersist === "always")
    ) {
      icon = <InfoIcon className="size-4 text-muted-foreground" />;
      label = acceptedPersist === "session" ? "Session allow requested" : "Always allow requested";
    } else if (acceptedPersist === "session") {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Approved for this session";
    } else if (acceptedPersist === "always") {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Always allowed";
    } else if (accepted && isClaudeMcpUrl) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = "Link allowed";
    } else if (accepted) {
      icon = <CheckIcon className="size-4 text-success" />;
      label = isExitPlanMode ? "Plan approved" : "Approved";
    }

    // The gating message ("Claude wants to call **AskUserQuestion**") is
    // written in pending tense. On a question or plan card the ask has
    // already happened and the user answered it, so echoing it reads as
    // if the prompt were still outstanding — the answers below and the
    // verdict label already say what happened. The pending card omits it
    // for the same reason: purposeful content instead of the raw ask.
    const showGatingMessage = !isCommandApproval && !isAskUserQuestion && !isExitPlanMode;
    const hasBody =
      requesterLine !== null ||
      showGatingMessage ||
      isCommandApproval ||
      submittedAnswers !== null ||
      planRejectionFeedback !== null ||
      promptExpired;

    return (
      <Alert
        data-testid="approval-card"
        data-state="responded"
        className={cn("flex flex-col gap-1 border-muted", className)}
      >
        <AlertTitle className="flex items-center gap-2 text-ui">
          {icon}
          {label}
          {policyLabel && <span className="text-muted-foreground text-sm">· {policyLabel}</span>}
        </AlertTitle>
        {hasBody && (
          <AlertDescription className="flex flex-col gap-1 text-sm">
            {requesterLine}
            {isCodexCommandApproval ? (
              <>
                {codexCommand.reason && <span>{codexCommand.reason}</span>}
                <pre className="max-h-64 overflow-auto rounded bg-muted px-2 py-1 font-mono text-sm whitespace-pre-wrap">
                  {codexCommand.command}
                </pre>
                {codexCommand.cwd && (
                  <span>
                    <span className="text-muted-foreground">cwd: </span>
                    <code className="rounded bg-muted px-1 py-0.5 font-mono text-sm">
                      {codexCommand.cwd}
                    </code>
                  </span>
                )}
                {acceptedWithExecPolicy && execPolicyPrefix && (
                  <span>
                    Remembered command prefix:{" "}
                    <code className="inline-block max-h-64 overflow-y-auto break-all rounded bg-muted px-1 align-top font-mono text-sm">
                      {execPolicyPrefix}
                    </code>
                  </span>
                )}
              </>
            ) : shellApproval ? (
              <ShellApprovalDetails approval={shellApproval} message={message} cwd={cwd} />
            ) : showGatingMessage ? (
              <>
                <ElicitationMessage message={message} className="whitespace-pre-line" />
                {agyPermission?.actionDescription && (
                  <span
                    className="text-sm text-muted-foreground"
                    data-testid="agy-action-description"
                  >
                    {agyPermission.actionDescription}
                  </span>
                )}
              </>
            ) : null}
            {acceptedDirectories && directoryScope}
            {submittedAnswers !== null && (
              <ul className="flex flex-col gap-0.5">
                {Object.entries(submittedAnswers).map(([q, ans]) => (
                  <li key={q} className="flex flex-wrap items-baseline gap-x-1.5">
                    <span className="text-muted-foreground">{q}</span>
                    <span className="font-medium">
                      <SubmittedAnswer answer={ans} />
                    </span>
                  </li>
                ))}
              </ul>
            )}
            {planRejectionFeedback !== null && (
              <span className="italic" data-testid="plan-rejection-feedback">
                “{planRejectionFeedback}”
              </span>
            )}
            {promptExpired && (
              <span className="text-muted-foreground" data-testid="prompt-expired-hint">
                Nobody answered before the agent stopped waiting. Send a message to continue.
              </span>
            )}
          </AlertDescription>
        )}
      </Alert>
    );
  }

  // Pending state.
  return (
    <Alert
      data-testid="approval-card"
      data-state="pending"
      className={cn("flex flex-col gap-2 py-3 px-4", className)}
    >
      <AlertTitle className="flex items-center gap-2 text-ui">
        {isCommandApproval ? (
          <TerminalIcon className="size-4 text-yellow-600 dark:text-yellow-400" />
        ) : isExitPlanMode ? (
          <ClipboardListIcon className="size-4 text-yellow-600 dark:text-yellow-400" />
        ) : (
          <MessageCircleQuestionMark className="size-4 text-yellow-600 dark:text-yellow-400" />
        )}
        {isCommandApproval
          ? "Command approval"
          : isExitPlanMode
            ? "Plan review"
            : isAskUserQuestion
              ? askUserQuestionTitle
              : isMultiChoice
                ? "Choose an option"
                : "Approval required"}
        {policyLabel && !isAskUserQuestion && !isExitPlanMode && (
          <span className="text-muted-foreground text-sm">· {policyLabel}</span>
        )}
        {showPhase && !isMultiChoice && !isAskUserQuestion && !isExitPlanMode && (
          <span className="text-muted-foreground text-sm">({phase})</span>
        )}
      </AlertTitle>
      <AlertDescription className="flex flex-col gap-2">
        {requesterLine}
        {isExitPlanMode ? (
          <>
            <span>Claude finished planning and wants to proceed.</span>
            {readOnly ? (
              <>
                <div className="text-ui text-foreground">
                  <FilePathAwareMessageResponse>{planMarkdown}</FilePathAwareMessageResponse>
                </div>
                {waitingForEditor}
              </>
            ) : (
              <ExitPlanModeReview
                plan={planMarkdown}
                onAcceptAuto={submitAllowAllEdits}
                onAccept={() => submitBinary("accept")}
                onReject={submitPlanRejection}
                acceptKeys={approveKeys}
              />
            )}
          </>
        ) : isAskUserQuestion ? (
          readOnly ? (
            <>
              <ReadOnlyQuestions questions={askPayload.questions} />
              {waitingForEditor}
            </>
          ) : (
            <AskUserQuestionForm
              key={`${elicitationId}:${askQuestionsKey}`}
              elicitationId={elicitationId}
              questions={askPayload.questions}
              onSubmit={submitAnswers}
              onReject={() => submitBinary("decline")}
            />
          )
        ) : isCodexCommandApproval ? (
          <>
            <span>Codex wants to run this command.</span>
            <CommandApprovalDetails
              reason={codexCommand.reason}
              command={codexCommand.command}
              cwd={codexCommand.cwd}
            />
            {readOnly ? waitingForEditor : codexCommandButtons}
          </>
        ) : (
          <>
            {shellApproval ? (
              <ShellApprovalDetails approval={shellApproval} message={message} cwd={cwd} />
            ) : (
              <>
                <ElicitationMessage message={message} className="whitespace-pre-line" />
                {agyPermission?.actionDescription && (
                  <span
                    className="text-sm text-muted-foreground"
                    data-testid="agy-action-description"
                  >
                    {agyPermission.actionDescription}
                  </span>
                )}
                {agyPermission?.alwaysAllowPattern && (
                  <span className="text-sm text-muted-foreground">
                    Always allow saves a rule for this Omnigent session. New sessions have separate
                    rules.
                  </span>
                )}
                {bashCommand !== null ? (
                  <ShellCommandView subject={bashCommand} preview={formattedPreview} />
                ) : (
                  formattedPreview && (
                    <pre className="max-h-64 overflow-y-auto rounded bg-muted px-2 py-1 font-mono text-sm text-foreground whitespace-pre-wrap break-words">
                      {formattedPreview}
                    </pre>
                  )
                )}
                {cwd && <WorkingDirectory cwd={cwd} />}
              </>
            )}
            {fileEditDiff && fileEdit && (
              <FileEditApproval diff={fileEditDiff} toolInput={fileEdit.toolInput} />
            )}
            {directoryScope}
            {readOnly ? (
              <>
                {isMultiChoice && (
                  <ul className="flex flex-col gap-0.5 text-sm" data-testid="approval-card-options">
                    {optionLabels.map((optLabel) => (
                      <li key={optLabel}>{optLabel}</li>
                    ))}
                  </ul>
                )}
                {waitingForEditor}
              </>
            ) : isExternalUrl ? (
              <div className={cn("flex flex-wrap gap-2 pt-1", MOBILE_CHOICE_LIST_CLASS)}>
                {isClaudeMcpUrl && (
                  <p className="w-full text-sm text-muted-foreground">
                    Allowing the link gives consent to open it. Complete authorization on the
                    external page.
                  </p>
                )}
                <Button size="sm" className={MOBILE_CHOICE_CLASS} asChild>
                  <a href={url!} target="_blank" rel="noopener noreferrer">
                    <ExternalLinkIcon className="mr-1 size-3.5" />
                    Open approval page
                  </a>
                </Button>
                {isClaudeMcpUrl && (
                  <>
                    <Button size="sm" variant="outline" onClick={() => submitBinary("accept")}>
                      Allow link
                    </Button>
                    <Button size="sm" variant="outline" onClick={() => submitBinary("decline")}>
                      Decline
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => submit(elicitationId, "cancel")}
                    >
                      Cancel
                    </Button>
                  </>
                )}
              </div>
            ) : isSchemaForm ? (
              <ElicitationSchemaForm
                fields={schemaFormFields}
                onSubmit={submitSchemaAnswers}
                onReject={() => submitBinary("decline")}
              />
            ) : isMultiChoice ? (
              <div
                className={cn("flex flex-wrap gap-2 pt-1", MOBILE_CHOICE_LIST_CLASS)}
                data-testid="approval-card-options"
              >
                {optionLabels.map((optLabel) => (
                  <Button
                    key={optLabel}
                    size="sm"
                    variant="outline"
                    className={MOBILE_CHOICE_CLASS}
                    onClick={() => submitOption(optLabel)}
                  >
                    {optLabel}
                  </Button>
                ))}
              </div>
            ) : (
              binaryButtons
            )}
          </>
        )}
        {sendFailureNotice}
      </AlertDescription>
    </Alert>
  );
}

/**
 * Render an elicitation ``RenderItem`` as an ``ApprovalCard``. The prop
 * mapping lives here, in one place, so the two callers stay in sync:
 * ``BlockRenderer`` (inline in the message stream) and ``ChatPage``'s
 * pinned tray (pending cards lifted above the composer). Pass ``onSubmit``
 * to route the verdict somewhere other than the active chat store.
 */
export function ElicitationCard({
  item,
  onSubmit,
}: {
  item: Extract<RenderItem, { kind: "elicitation" }>;
  onSubmit?: SubmitApprovalFn;
}) {
  // A sub-agent's prompt is mirrored into its ancestors' streams with
  // ``targetSessionId`` naming the sub-agent that asked.
  const conversationId = useScopedConversationId();
  const requester =
    item.targetSessionId && conversationId && item.targetSessionId !== conversationId
      ? { sessionId: item.targetSessionId, ancestorSessionId: conversationId }
      : null;
  return (
    <ApprovalCard
      inChat
      elicitationId={item.elicitationId}
      nativeDelivery={item.nativeDelivery}
      message={item.message}
      phase={item.phase}
      policyName={item.policyName}
      contentPreview={item.contentPreview}
      requestedSchema={item.requestedSchema}
      url={item.url}
      status={item.status}
      response={item.response}
      askUserQuestion={item.askUserQuestion}
      exitPlanMode={item.exitPlanMode}
      fileEdit={item.fileEdit}
      cwd={item.cwd}
      codexCommand={item.codexCommand}
      allowAllEdits={item.allowAllEdits}
      allowAutoMode={item.allowAutoMode}
      permissionDirectories={item.permissionDirectories}
      rememberScope={item.rememberScope}
      codexPersistModes={item.codexPersistModes}
      agyPermission={item.agyPermission}
      shellCommand={item.shellCommand}
      onSubmit={onSubmit}
      requester={requester}
      sendFailure={item.sendFailure ?? null}
    />
  );
}
