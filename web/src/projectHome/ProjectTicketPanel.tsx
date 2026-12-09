import {
  createContext,
  Fragment,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
  type Ref,
} from "react";
import { useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import {
  BotIcon,
  CheckIcon,
  ExternalLinkIcon,
  FileIcon,
  GitPullRequestIcon,
  LinkIcon,
  Maximize2Icon,
  Minimize2Icon,
  PaperclipIcon,
  PencilIcon,
  PlusIcon,
  RotateCcwIcon,
  TagsIcon,
  UserRoundIcon,
  XIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectSeparator,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { type AutoLoadBudget, useLoadMoreWhenVisible } from "@/components/InfiniteScrollSentinel";
import { nearestScrollParent } from "@/lib/scrollParent";
import { useKeepPlaceWhenEarlierLoads } from "./useKeepPlaceWhenEarlierLoads";
import { TicketSignOffClient } from "./TicketSignOffClient";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useNow } from "@/hooks/useNow";
import { useViewerId } from "@/hooks/useViewerId";
import { isCommandEnterSubmitKey } from "@/lib/hotkeys";
import {
  isComposerAltNewlineKey,
  isComposerSendKey,
  readSubmitWithModEnter,
} from "@/lib/composerSendShortcutPreferences";
import { insertComposerText } from "@/lib/composerText";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { absoluteTime, relativeTime } from "@/lib/relativeTime";
import { Link, useSearchParams, useReplaceSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { WorkspaceFileIcon } from "@/shell/WorkspaceFileIcon";
import { IdentityProposalCards } from "./IdentityProposalCards";
import { FileUploadTime } from "./ProjectFiles";
import { LinkDialog, TicketFileFilesControl } from "./ProjectFilesView";
import {
  MarkdownLinkActionContext,
  type MarkdownLinkAction,
} from "@/components/blocks/markdownLinkAction";
import { ProjectOrchestrator } from "./ProjectOrchestrator";
import {
  addTicketOutputs,
  createTicket,
  getProjectFile,
  isProjectFilePath,
  getTicket,
  getTicketPullRequests,
  isCancelledStage,
  labelChanges,
  openProjectFile,
  saveProjectLink,
  ticketOutputs,
  ticketEventStage,
  ticketNumberLabel,
  type ProjectTicket,
  type TicketEvent,
  type TicketFinalUpdate,
  type TicketOutput,
  type TicketPullRequestStatus,
  type TicketLabel,
} from "@/lib/projectTicketsApi";
import { getCurrentUserId } from "@/lib/identity";
import { ProjectSessionPanel } from "./ProjectSessionPanel";
import { TICKET_ASK_PARAM, TICKET_COMPOSE_PARAM, ticketPanelSearch } from "./projectHomeNavigation";
import { TicketAgents } from "./TicketAgents";
import { TicketAskButton } from "./TicketAskButton";
import {
  ASSIGNEE_LABEL_KEY,
  assigneeChanges,
  TicketAssigneePicker,
  ticketAssignee,
} from "./TicketAssigneePicker";
import { TicketCopyLinkButton } from "./TicketCopyLinkButton";
import { MobileHeaderControlPortal } from "@/shell/MobileHeaderControlsSlot";
import { TicketNumberCopy } from "./TicketNumber";
import { TicketOwnerPicker } from "./TicketOwnerPicker";
import { TicketCostBadge, TicketCostRow } from "./ProjectCost";
import { PersonaAvatar } from "@/components/PersonaAvatar";
import { SessionImage } from "@/components/SessionImage";
import { MentionTextarea } from "./MentionTextarea";
import { TicketApprovalBox } from "./TicketApprovals";
import { TicketDecisionBox } from "./TicketDecisionBox";
import { needsWhom } from "./ticketWaitingOn";
import { TicketAnswerReceipt } from "./TicketAnswerReceipt";
import { usePersonaForSession, useProjectPersonaLookup } from "./usePersonaSessions";
import { chipMentions, payloadCc, payloadMentions, type PersonaMention } from "./personaMentions";
import { MentionFormsContext, TicketCommentBody } from "./TicketCommentBody";
import { useMentionForms } from "./useProjectPeople";
import { TicketFileLinks } from "./TicketFileLinks";
import {
  TicketImageAttachButton,
  TicketImageDropZone,
  TicketImagePreviews,
  TicketMarkdown,
  useTicketImageUpload,
} from "./ticketImages";
import { ActingFor, PersonAvatar, PersonName, RequesterName } from "./TicketActor";
import { TicketSessionAvatar, TicketSessionLink } from "./TicketSessionLink";
import {
  githubCommitBase,
  TicketError,
  TicketLabels,
  TicketShipStatusBadge,
  TicketStageIcon,
} from "./TicketControls";
import { TicketFollowUps, TicketRelatedTickets } from "./TicketRelatedTickets";
import { TicketShipBlocker } from "./TicketShipBlocker";
import { SUMMARY_MIN_EVENTS, TicketHistorySummary } from "./TicketHistorySummary";
import { TicketPullRequestPills } from "./TicketPullRequestPills";
import { parseAskPosition, useTicketAsk } from "./useTicketAsk";
import { useTicketSeen } from "./useTicketSeen";
import {
  newTicketDraftKey,
  ticketCommentDraftKey,
  useTicketDraft,
  writeTicketDraft,
} from "./ticketTextDrafts";
import { useProjectAgentSession, useProjectRecord } from "./useProjectAgentSession";
import { useContentWidth } from "./boardLaneLayout";
import { externalUrl, isPullRequestLink, linkLabel, linkType } from "./externalLinks";
import {
  useTicket,
  useTicketActions,
  useTicketActivity,
  useTicketEvents,
  useTicketProject,
  useTicketLifecycleEnabled,
  useTicketStages,
} from "./useProjectTickets";

// The server's limits for a ticket description and a comment, images included.
const TICKET_DESCRIPTION_MAX_CHARS = 3000;
const TICKET_COMMENT_MAX_CHARS = 2000;

interface TicketExpansionProps {
  expanded?: boolean;
  onExpandedChange?: (expanded: boolean) => void;
  /** A phone shows the ticket as its own page; the top bar's corner buttons replace the panel's bar. */
  phonePage?: boolean;
}

// An expanded ticket moves its properties into a right-hand column once the panel is this wide,
// which a 1280 px window reaches with the sidebar open.
const TWO_COLUMN_MIN_WIDTH_PX = 900;

/** Whether the panel shows its aside as a right-hand column. */
const PanelColumnsContext = createContext(false);

/** Body content that the right-hand column shows instead, while it's open. */
function MainColumnOnly({ children }: { children: ReactNode }) {
  return useContext(PanelColumnsContext) ? null : children;
}

function Panel({
  title,
  heading,
  onClose,
  children,
  footer,
  actions,
  aside,
  expanded = false,
  onExpandedChange,
  phonePage = false,
}: {
  title: string;
  /** The bar's "T-309 · Merged · <title>", for a ticket whose body also shows its title. */
  heading?: { number?: number | null; stage: string };
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  /** Header buttons placed before expand and close. */
  actions?: ReactNode;
  /** A right-hand column, shown only while the panel is expanded and wide enough. */
  aside?: ReactNode;
} & TicketExpansionProps) {
  const expansionLabel = expanded ? "Restore ticket panel" : "Expand ticket";
  const sectionRef = useRef<HTMLElement>(null);
  const width = useContentWidth(sectionRef);
  const twoColumns = expanded && aside !== undefined && (width ?? 0) >= TWO_COLUMN_MIN_WIDTH_PX;
  return (
    <section
      ref={sectionRef}
      aria-label={title}
      className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden rounded-[16px] border bg-background"
    >
      {phonePage ? (
        <>
          <h2 className="sr-only">{title}</h2>
          {actions && (
            <MobileHeaderControlPortal sessionId={null}>{actions}</MobileHeaderControlPortal>
          )}
        </>
      ) : (
        <header className="flex h-11 shrink-0 items-center gap-2 border-b border-border/60 pr-1.5 pl-4">
          {heading ? (
            <>
              <h2 className="sr-only">{title}</h2>
              {/* The number and stage stay whole; a long title truncates, in full on hover. */}
              <p
                aria-hidden
                data-testid="ticket-bar-heading"
                title={[
                  heading.number != null ? ticketNumberLabel(heading.number) : null,
                  heading.stage,
                  title,
                ]
                  .filter(Boolean)
                  .join(" · ")}
                className="flex min-w-0 flex-1 items-baseline gap-1.5 text-sm text-muted-foreground"
              >
                {heading.number != null && (
                  <span className="shrink-0 tabular-nums">
                    {ticketNumberLabel(heading.number)} ·
                  </span>
                )}
                <span className="shrink-0">{heading.stage} ·</span>
                <span className="min-w-0 truncate font-medium text-foreground">{title}</span>
              </p>
            </>
          ) : (
            <h2 title={title} className="min-w-0 flex-1 truncate text-ui font-medium">
              {title}
            </h2>
          )}
          {actions}
          {onExpandedChange && (
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  className="text-muted-foreground"
                  aria-label={expansionLabel}
                  onClick={() => onExpandedChange(!expanded)}
                >
                  {expanded ? <Minimize2Icon aria-hidden /> : <Maximize2Icon aria-hidden />}
                </Button>
              </TooltipTrigger>
              <TooltipContent side="bottom">{expansionLabel}</TooltipContent>
            </Tooltip>
          )}
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                variant="ghost"
                size="icon-sm"
                className="text-muted-foreground"
                aria-label="Close panel"
                onClick={onClose}
              >
                <XIcon aria-hidden />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="bottom">Close</TooltipContent>
          </Tooltip>
        </header>
      )}
      {/* The main column keeps the same elements in both layouts, so drafts survive a switch. */}
      <div className="flex min-h-0 flex-1">
        <div className="flex min-w-0 flex-1 flex-col">
          {/* The activity list keeps its own place when earlier items load, so the browser's own
              scroll anchoring would move it twice. */}
          <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain [overflow-anchor:none]">
            <div
              className={cn(
                "mx-auto w-full space-y-6 p-5",
                twoColumns ? "max-w-[80ch]" : "max-w-[72ch]",
              )}
            >
              <PanelColumnsContext.Provider value={twoColumns}>
                {children}
              </PanelColumnsContext.Provider>
            </div>
          </div>
          {footer && (
            <div
              className={cn(
                "max-h-[45%] shrink-0 overflow-y-auto overscroll-contain p-3",
                // Two columns are set apart by space; the comment box already has its own border.
                !twoColumns && "border-t border-border/60",
              )}
            >
              <div className={cn("mx-auto", twoColumns ? "max-w-[80ch]" : "max-w-[72ch]")}>
                {footer}
              </div>
            </div>
          )}
        </div>
        {twoColumns && (
          <aside
            aria-label="Ticket properties"
            className="w-88 shrink-0 space-y-6 overflow-y-auto overscroll-contain p-5"
          >
            {aside}
          </aside>
        )}
      </div>
    </section>
  );
}

export function ProjectOrchestratorPanel({
  projectName,
  ticket,
}: {
  projectName: string;
  onClose: () => void;
  ticket?: { id: string; title: string };
}) {
  return <ProjectOrchestrator projectName={projectName} ticket={ticket} />;
}

export function ProjectTicketPanel({
  projectName,
  ticketId,
  onClose,
  onCreated,
  expanded,
  onExpandedChange,
  phonePage,
}: {
  projectName: string;
  ticketId: string;
  onClose: () => void;
  onCreated: (ticketId: string) => void;
} & TicketExpansionProps) {
  const { projectId, projects, ensure } = useTicketProject(projectName);
  const client = useQueryClient();
  const [assignee, setAssignee] = useState<string | null>(null);
  const create = useMutation({
    mutationFn: async (body: { title: string; description: string }) =>
      createTicket(await ensure.mutateAsync(), {
        ...body,
        ...(assignee ? { labels: [{ key: ASSIGNEE_LABEL_KEY, value: assignee }] } : {}),
      }),
    onSuccess: (ticket) => {
      setAssignee(null);
      writeTicketDraft(newTicketDraftKey(projectName, "title"), "");
      writeTicketDraft(newTicketDraftKey(projectName, "description"), "");
      void client.invalidateQueries({ queryKey: ["project-tickets", ticket.project_id] });
      onCreated(ticket.id);
    },
  });
  if (ticketId === "new")
    return (
      <Panel
        title="New ticket"
        onClose={onClose}
        expanded={expanded}
        onExpandedChange={onExpandedChange}
        phonePage={phonePage}
      >
        <TicketEditor
          key={projectName}
          draftProjectName={projectName}
          resolveProjectId={async () => projectId ?? (await ensure.mutateAsync())}
          mentionProjectId={projectId ?? null}
          // The full form always sends both fields.
          onSave={(body) =>
            create.mutate({ title: body.title ?? "", description: body.description ?? "" })
          }
          pending={create.isPending}
          error={create.error}
          disabled={projects.isLoading || projects.isError}
          extraFields={
            <TicketAssigneePicker
              projectId={projectId}
              value={assignee}
              onChange={setAssignee}
              disabled={create.isPending}
            />
          }
        />
        <TicketError error={projects.error} />
      </Panel>
    );
  if (!projectId)
    return (
      <Panel
        title="Ticket"
        onClose={onClose}
        expanded={expanded}
        onExpandedChange={onExpandedChange}
        phonePage={phonePage}
      >
        {projects.isLoading ? (
          <Spinner aria-label="Loading ticket" />
        ) : (
          <p role="alert">Ticket not found.</p>
        )}
        <TicketError error={projects.error} />
      </Panel>
    );
  return (
    <TicketDetails
      key={`${projectId}:${ticketId}`}
      projectId={projectId}
      projectName={projectName}
      ticketId={ticketId}
      onClose={onClose}
      expanded={expanded}
      onExpandedChange={onExpandedChange}
      phonePage={phonePage}
    />
  );
}

/** Mod+Enter submits through `requestSubmit`, so native validation and `onSubmit` guards still apply. */
function submitOnCommandEnter(event: KeyboardEvent<HTMLFormElement>) {
  if (!isCommandEnterSubmitKey(event.nativeEvent)) return;
  event.preventDefault();
  event.stopPropagation();
  event.currentTarget.requestSubmit();
}

function TicketEditor({
  ticket,
  onSave,
  onCancel,
  pending,
  error,
  disabled = false,
  resolveProjectId,
  draftProjectName,
  fields = "all",
  extraFields,
  mentionProjectId,
}: {
  /**
   * Offer @mentions of the project's team members and people in the description. Only a
   * new ticket's description delivers them; null while the project doesn't exist yet.
   */
  mentionProjectId?: string | null;
  /** Shown under the description, e.g. the new ticket's assignee. */
  extraFields?: ReactNode;
  resolveProjectId: () => Promise<string>;
  /** Which fields the form edits; an existing ticket's title and description edit separately. */
  fields?: "all" | "title" | "description";
  /** Persist the unsaved form as this project's new-ticket draft. */
  draftProjectName?: string;
  ticket?: ProjectTicket;
  onSave: (body: { title?: string; description?: string }) => void;
  onCancel?: () => void;
  pending: boolean;
  error: Error | null;
  disabled?: boolean;
}) {
  const [title, setTitle] = useTicketDraft(
    draftProjectName && newTicketDraftKey(draftProjectName, "title"),
    ticket?.title ?? "",
  );
  const [description, setDescription] = useTicketDraft(
    draftProjectName && newTicketDraftKey(draftProjectName, "description"),
    ticket?.description ?? "",
  );
  const mobile = useIsMobileViewport();
  const images = useTicketImageUpload(resolveProjectId);
  const [tooLong, setTooLong] = useState<Error | null>(null);
  const [dropTarget, setDropTarget] = useState<HTMLFormElement | null>(null);
  const editsTitle = fields !== "description";
  const editsDescription = fields !== "title";
  return (
    <form
      ref={setDropTarget}
      className="relative space-y-4"
      onKeyDown={submitOnCommandEnter}
      onSubmit={(event) => {
        event.preventDefault();
        if ((editsTitle && !title.trim()) || pending || disabled || images.uploading) return;
        if (!editsDescription) {
          onSave({ title: title.trim() });
          return;
        }
        const body = images.withImages(description);
        setTooLong(
          body.length > TICKET_DESCRIPTION_MAX_CHARS
            ? new Error(
                "The description and its images are too long; remove an image or shorten the text.",
              )
            : null,
        );
        if (body.length > TICKET_DESCRIPTION_MAX_CHARS) return;
        onSave(editsTitle ? { title: title.trim(), description: body } : { description: body });
      }}
    >
      {editsTitle && (
        <label className="grid gap-2 text-sm">
          Title
          <Input
            autoFocus={!mobile}
            name="title"
            className="focus-visible:ring-0"
            autoComplete="off"
            required
            maxLength={160}
            value={title}
            onChange={(event) => setTitle(event.target.value)}
            placeholder="What needs to get done?"
            disabled={pending}
          />
        </label>
      )}
      {editsDescription && (
        <label className="grid gap-2 text-sm">
          <span className={fields === "description" ? "sr-only" : undefined}>
            Description <span className="text-muted-foreground">(optional)</span>
          </span>
          {mentionProjectId !== undefined ? (
            <MentionTextarea
              projectId={mentionProjectId}
              name="description"
              className="focus-visible:ring-0"
              rows={6}
              maxLength={TICKET_DESCRIPTION_MAX_CHARS}
              value={description}
              onValueChange={setDescription}
              onPaste={images.onPaste}
              placeholder="What should change? Done when… type @ to cc a team member or person"
              disabled={pending}
            />
          ) : (
            <Textarea
              autoFocus={fields === "description" && !mobile}
              name="description"
              className="focus-visible:ring-0"
              rows={6}
              maxLength={TICKET_DESCRIPTION_MAX_CHARS}
              value={description}
              onChange={(event) => setDescription(event.target.value)}
              onPaste={images.onPaste}
              placeholder="What should change? Done when…"
              disabled={pending}
            />
          )}
          <TicketImagePreviews upload={images} className="px-0 pb-0" />
        </label>
      )}
      {editsDescription && (
        <TicketImageDropZone target={dropTarget} onFiles={images.attach} disabled={pending} />
      )}
      {images.uploading && <p className="text-xs text-muted-foreground">Uploading image…</p>}
      {extraFields}
      <TicketError error={images.error} />
      <TicketError error={tooLong} />
      <TicketError error={error} />
      <div className="flex justify-end gap-2">
        {editsDescription && <TicketImageAttachButton onFiles={images.attach} disabled={pending} />}
        <span className="flex-1" />
        {onCancel && (
          <Button type="button" variant="ghost" disabled={pending} onClick={onCancel}>
            Cancel
          </Button>
        )}
        <Button
          type="submit"
          loading={pending}
          disabled={disabled || images.uploading || (editsTitle && !title.trim())}
        >
          {ticket ? "Save changes" : "Create ticket"}
        </Button>
      </div>
    </form>
  );
}

function TicketDetails({
  projectId,
  projectName,
  ticketId,
  onClose,
  expanded,
  onExpandedChange,
  phonePage,
}: {
  projectId: string;
  projectName: string;
  ticketId: string;
  onClose: () => void;
} & TicketExpansionProps) {
  const query = useTicket(projectId, ticketId);
  // File paths in text without an authoring session resolve against the project's agent.
  const projectSessionId = useProjectAgentSession(projectId).sessionId;
  const { update, comment, owner } = useTicketActions(projectId);
  const viewerId = useViewerId();
  const personaLookup = useProjectPersonaLookup(projectId);
  const mentionForms = useMentionForms(projectId);
  const linkAttach = useTicketLinkAttach(projectId, ticketId);
  // "Answer in a comment" puts the asker's mention in the composer and focuses it.
  const [composerPrefill, setComposerPrefill] = useState<ComposerPrefill | null>(null);
  // Title and description edit separately, each in place.
  const [editing, setEditing] = useState<"title" | "description" | null>(null);
  const lifecycle = useTicketLifecycleEnabled();
  const configuration = useTicketStages(projectId);
  const stages = configuration.data?.stages ?? [];
  // The project's record is already polled by the page; this reads the same cache.
  const repositoryUrl = useProjectRecord(projectId).data?.config?.repository?.url ?? null;
  const [searchParams] = useSearchParams();
  const replaceSearchParams = useReplaceSearchParams();
  const chatSessionId = searchParams.get("session");
  const orchestratorChat =
    searchParams.get("view") === "chat" ||
    searchParams.has("orchestrator") ||
    searchParams.get("agent") === "primary";
  const chatting = !!chatSessionId || orchestratorChat;
  const closeChat = () => {
    const next = new URLSearchParams(ticketPanelSearch(ticketId, searchParams));
    if (searchParams.get("view") === "chat" || searchParams.get("agent") === "primary")
      next.set("view", "board");
    replaceSearchParams(next);
  };
  // "Comment on the ticket" from one of its files lands with the comment box focused.
  const composeRequested = searchParams.get(TICKET_COMPOSE_PARAM) === "1";
  const ticketLoaded = query.data !== undefined;
  useEffect(() => {
    if (!composeRequested || !ticketLoaded) return;
    setComposerPrefill((previous) => ({ text: "", nonce: (previous?.nonce ?? 0) + 1 }));
    const next = new URLSearchParams(searchParams);
    next.delete(TICKET_COMPOSE_PARAM);
    replaceSearchParams(next);
  }, [composeRequested, ticketLoaded, searchParams, replaceSearchParams]);
  const ticket = query.data;
  if (!ticket)
    return (
      <Panel
        title="Ticket"
        onClose={onClose}
        expanded={expanded}
        onExpandedChange={onExpandedChange}
        phonePage={phonePage}
      >
        {query.isPending && <Spinner aria-label="Loading ticket" />}
        <TicketError error={query.error} />
        {query.isError && (
          <Button variant="ghost" onClick={() => void query.refetch()}>
            Try again
          </Button>
        )}
      </Panel>
    );
  // The stage picker and Reopen. In the properties column the picker can shrink, so they share a row.
  const stageControls = (fit = false) => (
    <>
      <Select
        value={ticket.stage_id}
        disabled={update.isPending || configuration.isPending || configuration.isError}
        onValueChange={(value) => {
          update.reset();
          const stage = stages.find((candidate) => candidate.id === value);
          if (!stage) return;
          update.mutate({ id: ticketId, changes: { stage_id: value } });
        }}
      >
        <SelectTrigger
          size="sm"
          aria-label="Ticket stage"
          className={cn("h-7 border-border/60 bg-muted/30", fit ? "min-w-0" : "shrink-0")}
        >
          <SelectValue placeholder={ticket.stage_id} />
        </SelectTrigger>
        <SelectContent>
          {stages
            .filter((stage) => !stage.is_complete)
            .map((stage) => (
              <SelectItem key={stage.id} value={stage.id}>
                <TicketStageIcon stage={stage} />
                {stage.name}
              </SelectItem>
            ))}
          {/* End stages finish the ticket; with several, they're grouped as the ways to finish. */}
          {stages.filter((stage) => stage.is_complete).length > 1 && <SelectSeparator />}
          <SelectGroup>
            {stages.filter((stage) => stage.is_complete).length > 1 && (
              <SelectLabel>Finish as</SelectLabel>
            )}
            {stages
              .filter((stage) => stage.is_complete)
              .map((stage) => (
                <SelectItem key={stage.id} value={stage.id}>
                  <TicketStageIcon stage={stage} />
                  {stage.name}
                </SelectItem>
              ))}
          </SelectGroup>
        </SelectContent>
      </Select>
      {stages.length > 1 &&
        stages.some((stage) => stage.id === ticket.stage_id && stage.is_complete) && (
          <Button
            size="sm"
            variant="outline"
            className="shrink-0"
            disabled={update.isPending}
            aria-label={`Reopen: move back to ${stages[0].name}`}
            title={`Move back to ${stages[0].name}`}
            onClick={() => {
              update.reset();
              update.mutate({ id: ticketId, changes: { stage_id: stages[0].id } });
            }}
          >
            <RotateCcwIcon aria-hidden />
            Reopen
          </Button>
        )}
    </>
  );
  const assigneePicker = (className?: string) => (
    <TicketAssigneePicker
      className={className}
      projectId={projectId}
      value={ticketAssignee(ticket.labels)}
      disabled={update.isPending}
      onChange={(name) => {
        update.reset();
        update.mutate({ id: ticketId, changes: assigneeChanges(name) });
      }}
    />
  );
  const ownerPicker = (className?: string) => (
    <TicketOwnerPicker
      className={className}
      projectId={projectId}
      value={ticket.owner_id ?? ticket.requested_by ?? null}
      viewer={viewerId}
      disabled={owner.isPending}
      onChange={(ownerId) => {
        owner.reset();
        owner.mutate({ id: ticketId, ownerId });
      }}
    />
  );
  // A merged ticket's commits are upstream in the project's repository; a cancelled one's
  // never went there. Without a GitHub repository on the project the SHA stays plain.
  const ticketStage = stages.find((stage) => stage.id === ticket.stage_id);
  const merged = ticketStage?.is_complete === true && !isCancelledStage(ticketStage);
  const commitBase = merged ? githubCommitBase(repositoryUrl) : null;
  const labelControls = (className?: string) => (
    <>
      {ticket.labels.length > 0 && (
        <TicketLabels
          labels={ticket.labels}
          waitingOn={ticket.waiting_on}
          commitBase={commitBase}
          className={className}
        />
      )}
      {ticket.ship_status && <TicketShipStatusBadge status={ticket.ship_status} />}
      <LabelEditor
        labels={ticket.labels}
        disabled={update.isPending}
        error={update.error}
        onChange={(labels) =>
          update.mutate({ id: ticketId, changes: labelChanges(ticket.labels, labels) })
        }
      />
    </>
  );
  const propertyErrors = (
    <>
      <TicketError error={configuration.error} />
      <TicketError error={owner.error} />
    </>
  );
  const requester = ticket.requested_by ? (
    <RequesterName requestedBy={ticket.requested_by} viewer={getCurrentUserId()} />
  ) : null;
  const attachments = (
    <>
      <TicketOutputs projectId={projectId} ticketId={ticketId} />
      {lifecycle && <TicketRelatedTickets projectId={projectId} ticketId={ticketId} />}
    </>
  );
  // An expanded, wide panel lists these on the right, with each property's name beside it.
  const propertiesColumn = (
    <>
      <div
        data-testid="ticket-panel-meta"
        className="grid grid-cols-[auto_minmax(0,1fr)] items-center gap-x-4 gap-y-3 text-sm"
      >
        <span className="text-muted-foreground">Stage</span>
        <div data-testid="ticket-panel-stage" className="flex min-w-0 items-center gap-2">
          {stageControls(true)}
        </div>
        <TicketCostRow projectId={projectId} ticketId={ticketId} />
        {assigneePicker("contents")}
        {ownerPicker("contents")}
        {requester && (
          <>
            <span className="text-muted-foreground">Requested by</span>
            <span data-testid="ticket-panel-requester" className="min-w-0 truncate">
              {requester}
            </span>
          </>
        )}
        <span className="self-start py-1 text-muted-foreground">Labels</span>
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          {labelControls("contents")}
        </div>
      </div>
      {propertyErrors}
      <TicketAgents projectId={projectId} ticket={ticket} compact={false} />
      {attachments}
    </>
  );
  return (
    <TicketPanelContexts mentionForms={mentionForms} linkAttach={linkAttach}>
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <div
          hidden={chatting}
          className={chatting ? "hidden" : "flex min-h-0 min-w-0 flex-1 flex-col"}
        >
          <Panel
            title={ticket.title}
            heading={{
              number: ticket.number,
              stage: stages.find((stage) => stage.id === ticket.stage_id)?.name ?? ticket.stage_id,
            }}
            actions={
              <TicketCopyLinkButton
                projectId={projectId}
                ticketId={ticketId}
                number={ticket.number}
              />
            }
            onClose={onClose}
            expanded={expanded}
            onExpandedChange={onExpandedChange}
            phonePage={phonePage}
            aside={propertiesColumn}
            footer={
              <TicketCommentComposer
                projectId={projectId}
                ticketId={ticketId}
                ticket={ticket}
                comment={comment}
                prefill={composerPrefill}
              />
            }
          >
            <div className="space-y-4">
              <div className="flex flex-col gap-1">
                <TicketNumberCopy number={ticket.number} />
                {editing === "title" ? (
                  <TicketEditor
                    ticket={ticket}
                    fields="title"
                    resolveProjectId={async () => projectId}
                    pending={update.isPending}
                    error={update.error}
                    onCancel={() => setEditing(null)}
                    onSave={(changes) =>
                      update.mutate(
                        { id: ticketId, changes },
                        { onSuccess: () => setEditing(null) },
                      )
                    }
                  />
                ) : (
                  <div className="flex items-start gap-2">
                    <h3 className="min-w-0 flex-1 text-xl leading-snug font-semibold text-pretty wrap-anywhere">
                      {ticket.title}
                    </h3>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          size="icon-sm"
                          variant="ghost"
                          className="text-muted-foreground"
                          aria-label="Edit title"
                          onClick={() => {
                            update.reset();
                            setEditing("title");
                          }}
                        >
                          <PencilIcon aria-hidden />
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent>Edit title</TooltipContent>
                    </Tooltip>
                  </div>
                )}
              </div>
              <TicketShipBlocker projectId={projectId} ticketId={ticketId} variant="panel" />
              {lifecycle && <TicketFollowUps projectId={projectId} ticket={ticket} />}
              <TicketSignOffs
                ticket={ticket}
                pending={update.isPending || comment.isPending}
                onApprove={(label) => {
                  update.reset();
                  // Add just this label, and only while a fresh read still asks for it, so a
                  // withdrawn ask isn't answered and other label edits are left alone.
                  void getTicket(projectId, ticketId)
                    .then((fresh) => {
                      const stillOffered = (fresh.sign_offs ?? []).some(
                        (offer) =>
                          offer.key === label.key &&
                          (offer.value ?? null) === (label.value ?? null),
                      );
                      if (!stillOffered) return void query.refetch();
                      update.mutate({
                        id: ticketId,
                        changes: { add_labels: [label] },
                      });
                    })
                    .catch(() => void query.refetch());
                }}
                onDecline={(label) =>
                  comment.mutate({
                    id: ticketId,
                    body: { text: `Not adding \`${label.key}\` yet.` },
                  })
                }
              />
              <MainColumnOnly>
                <div
                  data-testid="ticket-panel-meta"
                  className="flex flex-wrap items-center gap-x-2 gap-y-1.5"
                >
                  {stageControls()}
                  <TicketCostBadge projectId={projectId} ticketId={ticketId} />
                  {assigneePicker()}
                  {ownerPicker()}
                  {labelControls()}
                </div>
                {propertyErrors}
              </MainColumnOnly>
              <TicketApprovalBox
                ticket={ticket}
                sessionName={(sessionId) => personaLookup(sessionId)}
              />
              {ticket.my_answer &&
                !(ticket.waiting_on && needsWhom(ticket.waiting_on, viewerId)?.kind === "you") && (
                  <TicketAnswerReceipt
                    projectId={projectId}
                    ticketId={ticketId}
                    receipt={ticket.my_answer}
                    personaLookup={personaLookup}
                  />
                )}
              {ticket.waiting_on && (
                <TicketDecisionBox
                  projectId={projectId}
                  ticketId={ticketId}
                  waitingOn={ticket.waiting_on}
                  viewerId={viewerId}
                  personaLookup={personaLookup}
                  answering={comment.isPending}
                  signOffOffered={(ticket.sign_offs ?? []).length > 0}
                  requestedBy={ticket.requested_by ?? null}
                  pendingSignOffs={ticket.pending_sign_offs ?? []}
                  onAnswer={(text) => comment.mutate({ id: ticketId, body: { text, outputs: [] } })}
                  onAnswerInComment={(mention) =>
                    setComposerPrefill((previous) => ({
                      text: mention,
                      nonce: (previous?.nonce ?? 0) + 1,
                    }))
                  }
                  onShowAsk={(position) =>
                    document
                      .querySelector(`[data-ticket-event-position="${position}"]`)
                      ?.scrollIntoView({ block: "center", behavior: "smooth" })
                  }
                />
              )}
              {/* After the ask, which points the owner to the card below it. */}
              <IdentityProposalCards projectId={projectId} ticketId={ticketId} />
              <MainColumnOnly>
                <div className="space-y-1">
                  <TicketAgents projectId={projectId} ticket={ticket} />
                  {requester && (
                    <p
                      className="text-xs text-muted-foreground"
                      data-testid="ticket-panel-requester"
                    >
                      Requested by {requester}
                    </p>
                  )}
                </div>
              </MainColumnOnly>
              <section aria-label="Description" className="space-y-2">
                <div className="flex items-center gap-2">
                  <h3 className="flex-1 text-[length:calc(var(--text-ui)+2px)] font-bold">
                    Description
                  </h3>
                  {editing !== "description" && ticket.description && (
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          size="icon-sm"
                          variant="ghost"
                          className="text-muted-foreground"
                          aria-label="Edit description"
                          onClick={() => {
                            update.reset();
                            setEditing("description");
                          }}
                        >
                          <PencilIcon aria-hidden />
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent>Edit description</TooltipContent>
                    </Tooltip>
                  )}
                </div>
                {editing === "description" ? (
                  <TicketEditor
                    ticket={ticket}
                    fields="description"
                    resolveProjectId={async () => projectId}
                    pending={update.isPending}
                    error={update.error}
                    onCancel={() => setEditing(null)}
                    onSave={(changes) =>
                      update.mutate(
                        { id: ticketId, changes },
                        { onSuccess: () => setEditing(null) },
                      )
                    }
                  />
                ) : ticket.description ? (
                  <TicketFileLinks sessionId={projectSessionId}>
                    <TicketMarkdown className="text-ui leading-relaxed">
                      {chipMentions(ticket.description, mentionForms)}
                    </TicketMarkdown>
                  </TicketFileLinks>
                ) : (
                  <Button
                    variant="ghost"
                    size="sm"
                    className="-ml-2 text-muted-foreground"
                    onClick={() => {
                      update.reset();
                      setEditing("description");
                    }}
                  >
                    <PlusIcon aria-hidden />
                    Add description
                  </Button>
                )}
              </section>
              {ticket.final_update && (
                <TicketFinalUpdateSection
                  update={ticket.final_update}
                  fallbackSessionId={projectSessionId}
                />
              )}
            </div>
            {!editing && <TicketError error={update.error} />}
            <MainColumnOnly>{attachments}</MainColumnOnly>
            <TicketActivity key={ticket.id} projectId={projectId} ticket={ticket} />
          </Panel>
        </div>
        {chatSessionId ? (
          <ProjectSessionPanel sessionId={chatSessionId} />
        ) : (
          orchestratorChat && (
            <ProjectOrchestratorPanel
              projectName={projectName}
              onClose={closeChat}
              ticket={ticket}
            />
          )
        )}
      </div>
    </TicketPanelContexts>
  );
}

/** The `@` forms and link adding a ticket's text and attachments share. */
function TicketPanelContexts({
  mentionForms,
  linkAttach,
  children,
}: {
  mentionForms: ReturnType<typeof useMentionForms>;
  linkAttach: TicketLinkAttach;
  children: ReactNode;
}) {
  return (
    <MentionFormsContext.Provider value={mentionForms}>
      <TicketLinkAttachContext.Provider value={linkAttach}>
        {children}
      </TicketLinkAttachContext.Provider>
    </MentionFormsContext.Provider>
  );
}

/** One-click answers to an ask waiting on the viewer's sign-off, such as `risk-ok`. */
function TicketSignOffs({
  ticket,
  pending,
  onApprove,
  onDecline,
}: {
  ticket: ProjectTicket;
  pending: boolean;
  onApprove: (label: TicketLabel) => void;
  onDecline: (label: TicketLabel) => void;
}) {
  const offers = ticket.sign_offs ?? [];
  if (offers.length === 0) return null;
  return (
    <section
      aria-label="Your sign-off"
      className="space-y-2 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3"
    >
      <p className="text-sm font-medium">This ticket is waiting on your sign-off.</p>
      {offers.map((label) => (
        <div key={label.key} className="flex flex-wrap items-center gap-2">
          <Button size="sm" disabled={pending} onClick={() => onApprove(label)}>
            Approve: add {label.key}
          </Button>
          <Button size="sm" variant="ghost" disabled={pending} onClick={() => onDecline(label)}>
            Decline
          </Button>
        </div>
      ))}
    </section>
  );
}

/** Text to put at the start of the comment box; a new ``nonce`` applies it again. */
interface ComposerPrefill {
  text: string;
  nonce: number;
}

function TicketCommentComposer({
  projectId,
  ticketId,
  ticket,
  comment,
  prefill,
}: {
  projectId: string;
  ticketId: string;
  ticket: ProjectTicket;
  comment: ReturnType<typeof useTicketActions>["comment"];
  prefill?: ComposerPrefill | null;
}) {
  const draftKey = ticketCommentDraftKey(projectId, ticketId);
  const [text, setText] = useTicketDraft(draftKey);
  const formRef = useRef<HTMLFormElement>(null);
  useEffect(() => {
    if (!prefill) return;
    const lead = prefill.text;
    if (lead) setText((current) => (current.startsWith(lead) ? current : `${lead}${current}`));
    const box = formRef.current?.querySelector<HTMLTextAreaElement>('textarea[name="comment"]');
    box?.focus();
    box?.scrollIntoView({ block: "nearest" });
    // Each click makes a new prefill, so it applies once per click.
  }, [prefill, setText]);
  const [attaching, setAttaching] = useState(false);
  const [outputUrl, setOutputUrl] = useState("");
  const [outputType, setOutputType] = useState<TicketOutput["type"]>("pull_request");
  const images = useTicketImageUpload(async () => projectId);
  const [tooLong, setTooLong] = useState<Error | null>(null);
  const [dropTarget, setDropTarget] = useState<HTMLDivElement | null>(null);
  const hasContent = Boolean(text.trim()) || images.images.length > 0;
  const mobile = useIsMobileViewport();
  /** Enter in the comment box follows chat's send-key setting; on a phone it adds a line. */
  const commentKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== "Enter" || event.defaultPrevented) return;
    // The box handles its own Enter; the form's Ctrl/Cmd+Enter stays for the link field.
    event.stopPropagation();
    if (isImeCompositionKeyEvent(event)) return;
    if (isComposerAltNewlineKey(event)) {
      event.preventDefault();
      const input = event.currentTarget;
      const kept = input.value.length - (input.selectionEnd - input.selectionStart);
      if (input.maxLength < 0 || kept < input.maxLength) insertComposerText(input, "\n");
    } else if (isComposerSendKey(event, readSubmitWithModEnter(), mobile)) {
      event.preventDefault();
      // Nothing to send does nothing, rather than raising the browser's required-field prompt.
      if (!event.repeat && hasContent) event.currentTarget.form?.requestSubmit();
    }
  };
  return (
    <form
      ref={formRef}
      className="space-y-2"
      onKeyDown={submitOnCommandEnter}
      onSubmit={(event) => {
        event.preventDefault();
        if (!hasContent || comment.isPending || images.uploading) return;
        const body = images.withImages(text).trim();
        setTooLong(
          body.length > TICKET_COMMENT_MAX_CHARS
            ? new Error(
                "The comment and its images are too long; remove an image or shorten the text.",
              )
            : null,
        );
        if (body.length > TICKET_COMMENT_MAX_CHARS) return;
        // The promise settles even if the user navigates away, so the posted draft still clears.
        comment
          .mutateAsync({
            id: ticketId,
            body: {
              text: body,
              outputs:
                attaching && outputUrl.trim() ? [{ type: outputType, url: outputUrl.trim() }] : [],
            },
          })
          .then(
            () => {
              writeTicketDraft(draftKey, "");
              setText("");
              images.clear();
              setOutputUrl("");
              setAttaching(false);
            },
            () => {}, // Shown through comment.error.
          );
      }}
    >
      <div
        ref={setDropTarget}
        className="relative rounded-xl border border-input bg-background focus-within:border-ring"
      >
        <TicketImageDropZone
          target={dropTarget}
          onFiles={images.attach}
          disabled={comment.isPending}
        />
        <MentionTextarea
          projectId={projectId}
          name="comment"
          aria-label="Add a comment"
          required={!images.images.length}
          maxLength={TICKET_COMMENT_MAX_CHARS}
          rows={2}
          className="max-h-36 min-h-16 resize-none rounded-none border-0 px-3 shadow-none focus-visible:ring-0"
          value={text}
          disabled={comment.isPending}
          onValueChange={setText}
          onKeyDown={commentKeyDown}
          onPaste={images.onPaste}
          placeholder="Add a comment… type @ to cc a team member or person"
        />
        <TicketImagePreviews upload={images} className="px-3" />
        {attaching && (
          <div className="flex flex-wrap items-center gap-2 border-t border-border/60 p-2">
            <Select
              value={outputType}
              disabled={comment.isPending}
              onValueChange={(value) => setOutputType(value as TicketOutput["type"])}
            >
              <SelectTrigger size="sm" aria-label="Output type">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="pull_request">Pull request</SelectItem>
                <SelectItem value="link">Link</SelectItem>
              </SelectContent>
            </Select>
            <Input
              name="output_url"
              type="url"
              pattern="https?://.+"
              autoComplete="off"
              spellCheck={false}
              maxLength={2048}
              className="min-w-36 flex-1 focus-visible:ring-0"
              value={outputUrl}
              disabled={comment.isPending}
              onChange={(event) => setOutputUrl(event.target.value)}
              placeholder="https://…"
              aria-label="Output URL"
            />
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              disabled={comment.isPending}
              aria-label="Remove attachment"
              onClick={() => {
                setAttaching(false);
                setOutputUrl("");
              }}
            >
              <XIcon aria-hidden />
            </Button>
          </div>
        )}
        <div className="flex flex-wrap items-center justify-between gap-2 p-2 pt-0">
          <div className="flex min-w-0 flex-wrap items-center gap-1">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="text-muted-foreground"
              aria-expanded={attaching}
              disabled={comment.isPending || attaching}
              onClick={() => setAttaching(true)}
            >
              <LinkIcon aria-hidden />
              Attach link
            </Button>
            <TicketImageAttachButton onFiles={images.attach} disabled={comment.isPending} />
            <TicketAskButton projectId={projectId} ticket={ticket} disabled={comment.isPending} />
          </div>
          <Button
            type="submit"
            size="sm"
            className="ml-auto"
            loading={comment.isPending}
            disabled={!hasContent || images.uploading}
          >
            Comment
          </Button>
        </div>
      </div>
      {images.uploading && <p className="text-xs text-muted-foreground">Uploading image…</p>}
      <TicketError error={images.error} />
      <TicketError error={tooLong} />
      <TicketError error={comment.error} />
      <span role="status" className="sr-only">
        {comment.isSuccess ? "Comment added" : ""}
      </span>
    </form>
  );
}

function LabelEditor({
  labels,
  disabled,
  error,
  onChange,
}: {
  labels: TicketLabel[];
  disabled: boolean;
  error: Error | null;
  onChange: (labels: TicketLabel[]) => void;
}) {
  const [key, setKey] = useState("");
  const [value, setValue] = useState("");
  // The label last saved from this form, so it can say the save went through.
  const [submitted, setSubmitted] = useState<TicketLabel | null>(null);
  const isSaved = (label: TicketLabel) =>
    labels.some((item) => item.key === label.key && (item.value ?? "") === (label.value ?? ""));
  // Saving what's already there would change nothing, so Save waits for an edit.
  const unchanged = isSaved({ key: key.trim(), value });
  const saved = submitted !== null && !error && isSaved(submitted);
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          variant="ghost"
          size={labels.length ? "icon-sm" : "sm"}
          className="text-muted-foreground"
          aria-label={labels.length ? "Edit labels" : "Add labels"}
        >
          <TagsIcon aria-hidden />
          {labels.length === 0 && "Labels"}
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        aria-label="Edit labels"
        className="max-w-[calc(100vw-2rem)] gap-3 p-3"
      >
        <h3 className="text-sm font-medium">Labels</h3>
        {labels.length > 0 && (
          <ul className="max-h-48 space-y-1 overflow-y-auto">
            {labels.map((label) => (
              <li key={label.key} className="flex min-w-0 items-center gap-2">
                <span className="min-w-0 flex-1 text-sm wrap-anywhere">
                  {label.key}
                  {label.value && <span className="text-muted-foreground">: {label.value}</span>}
                </span>
                <Button
                  variant="ghost"
                  size="icon-sm"
                  disabled={disabled}
                  aria-label={`Remove label ${label.key}`}
                  onClick={() => onChange(labels.filter((item) => item.key !== label.key))}
                >
                  <XIcon aria-hidden />
                </Button>
              </li>
            ))}
          </ul>
        )}
        <form
          className="grid gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            if (disabled || !key.trim() || unchanged) return;
            const next = { key: key.trim(), ...(value ? { value } : {}) };
            setSubmitted(next);
            onChange([...labels.filter((label) => label.key !== next.key), next]);
          }}
        >
          <Input
            name="label_key"
            className="focus-visible:ring-0"
            autoComplete="off"
            aria-label="Label key"
            placeholder="Key, e.g. needs-human…"
            maxLength={64}
            required
            disabled={disabled}
            value={key}
            onChange={(event) => {
              setKey(event.target.value);
              setSubmitted(null);
            }}
          />
          <Input
            name="label_value"
            className="focus-visible:ring-0"
            autoComplete="off"
            aria-label="Label value"
            placeholder="Value (optional)…"
            maxLength={256}
            disabled={disabled}
            value={value}
            onChange={(event) => {
              setValue(event.target.value);
              setSubmitted(null);
            }}
          />
          <Button
            type="submit"
            size="sm"
            className="justify-self-end"
            disabled={
              disabled ||
              !key.trim() ||
              unchanged ||
              (labels.length >= 20 && !labels.some((label) => label.key === key.trim()))
            }
          >
            <PlusIcon aria-hidden />
            Save label
          </Button>
          <p role="status" className="text-xs text-muted-foreground">
            {saved ? `Saved ${submitted.key}` : ""}
          </p>
        </form>
        <TicketError error={error} />
      </PopoverContent>
    </Popover>
  );
}

// Live PR state is a glance, not a feed: refresh it at most once a minute.
const PULL_REQUEST_STATUS_STALE_MS = 60_000;

/** Each pull request's live status by URL; empty while loading or when GitHub can't be read. */
function useTicketPullRequestStatuses(projectId: string, ticketId: string, enabled: boolean) {
  const query = useQuery({
    queryKey: ["project-tickets", projectId, ticketId, "pull-requests"],
    queryFn: () => getTicketPullRequests(projectId, ticketId),
    enabled,
    staleTime: PULL_REQUEST_STATUS_STALE_MS,
    retry: false,
  });
  return new Map((query.data?.data ?? []).map((status) => [status.url, status]));
}

/** Where a link is listed in a ticket's attachments: a pull request without its tab. */
function attachmentKey(href: string): string | null {
  const url = externalUrl(href);
  if (!url) return null;
  if (!isPullRequestLink(url)) return url.href;
  const request = url.pathname.match(/^.*?\/(?:pull|pull-requests|merge_requests)\/[1-9][0-9]*/);
  return `${url.origin}${request?.[0] ?? url.pathname}`;
}

interface TicketLinkAttach {
  /** Add a link to Attachments, or a pull request to Pull requests, with no comment. */
  attach: (url: string, title?: string) => Promise<void>;
  /** The links already there, by {@link attachmentKey}. */
  attached: ReadonlySet<string>;
  /** The link being added now, by its key. */
  adding: string | null;
}

const TicketLinkAttachContext = createContext<TicketLinkAttach | null>(null);

function useTicketLinkAttach(projectId: string, ticketId: string): TicketLinkAttach {
  const queryClient = useQueryClient();
  const events = useTicketEvents(projectId, ticketId, "output");
  const outputs = ticketOutputs(events.data?.pages.flatMap((page) => page.data) ?? []);
  // The Attachments list reads the same files, so a saved link's address costs no extra read.
  const files = useQueries({
    queries: outputs
      .filter((output) => output.type === "artifact" && isProjectFilePath(output.url))
      .map((output) => ({
        queryKey: ["project-file", output.url],
        queryFn: () => getProjectFile(output.url),
        staleTime: Infinity,
      })),
  });
  const add = useMutation({
    mutationFn: async ({ url, title }: { url: string; title?: string }) => {
      const address = externalUrl(url);
      if (!address) throw new Error("Use an address that starts with http:// or https://");
      if (isPullRequestLink(address)) {
        await addTicketOutputs(projectId, ticketId, [{ type: "pull_request", url: address.href }]);
        return;
      }
      const file = await saveProjectLink(projectId, {
        url: address.href,
        title: title || undefined,
        ticket_id: ticketId,
      });
      queryClient.setQueryData(["project-file", file.url], file);
      await addTicketOutputs(projectId, ticketId, [{ type: "artifact", url: file.url }]);
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["project-tickets", projectId] }),
  });
  const attached = new Set<string>();
  const note = (href: string | null | undefined) => {
    const key = href ? attachmentKey(href) : null;
    if (key) attached.add(key);
  };
  for (const output of outputs) if (output.type !== "artifact") note(output.url);
  for (const file of files) if (file.data?.kind === "link") note(file.data.link_url);
  // Until the activity reloads, the link just added already counts.
  if (add.isSuccess) note(add.variables.url);
  return {
    attach: async (url, title) => {
      await add.mutateAsync({ url, title });
    },
    attached,
    adding: add.isPending ? attachmentKey(add.variables.url) : null,
  };
}

/** After a link in a person's comment: add it to the ticket's Attachments. */
function PinLinkButton({ href, text }: { href: string; text: ReactNode }) {
  const links = useContext(TicketLinkAttachContext);
  const key = attachmentKey(href);
  if (!links || !key) return null;
  const pinned = links.attached.has(key);
  const adding = links.adding === key;
  const label = pinned ? "In Attachments" : "Add to Attachments";
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          aria-label={label}
          aria-disabled={pinned || adding || undefined}
          data-pinned={pinned || undefined}
          className="ml-1 inline-flex size-5 items-center justify-center rounded-sm align-middle text-muted-foreground opacity-0 transition-opacity group-hover/link-action:opacity-100 hover:bg-muted hover:text-foreground focus-visible:opacity-100 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none aria-disabled:cursor-default aria-disabled:hover:bg-transparent [@media(hover:none)]:opacity-100"
          onClick={() => {
            if (pinned || adding) return;
            const name = typeof text === "string" && text.trim() !== href ? text.trim() : "";
            links
              .attach(href, name || undefined)
              .catch((reason: unknown) =>
                toast.error(reason instanceof Error ? reason.message : "Couldn't add that link"),
              );
          }}
        >
          {adding ? (
            <Spinner className="size-3" />
          ) : pinned ? (
            <CheckIcon aria-hidden className="size-3.5" />
          ) : (
            <PaperclipIcon aria-hidden className="size-3.5" />
          )}
        </button>
      </TooltipTrigger>
      <TooltipContent>{label}</TooltipContent>
    </Tooltip>
  );
}

const pinLinkAction: MarkdownLinkAction = (href, text) => <PinLinkButton href={href} text={text} />;

function TicketOutputs({ projectId, ticketId }: { projectId: string; ticketId: string }) {
  const query = useTicketEvents(projectId, ticketId, "output");
  const outputs = ticketOutputs(query.data?.pages.flatMap((page) => page.data) ?? []);
  const pullRequestStatuses = useTicketPullRequestStatuses(
    projectId,
    ticketId,
    outputs.some((output) => output.type === "pull_request"),
  );
  const links = useContext(TicketLinkAttachContext);
  const [addingLink, setAddingLink] = useState(false);
  if (outputs.length === 0 && !query.error && !query.hasNextPage && !links) return null;
  return (
    <div className="space-y-4">
      {(
        [
          ["pull_request", "Pull requests"],
          ["attachment", "Attachments"],
        ] as const
      ).map(([kind, label]) => {
        const group = outputs.filter(
          (output) => (output.type === "pull_request") === (kind === "pull_request"),
        );
        // Activity loads oldest first; files and links read newest first, like the project Files.
        if (kind === "attachment") group.reverse();
        // Attachments always shows, so a link can be added before there is one.
        const addable = kind === "attachment" && links;
        return group.length > 0 || addable ? (
          <section key={kind} aria-label={label} className="space-y-2">
            <div className="flex items-center gap-2">
              <h3 className="flex-1 text-[length:calc(var(--text-ui)+2px)] font-bold">{label}</h3>
              {addable && (
                <Button
                  variant="ghost"
                  size="sm"
                  className="-mr-2 text-muted-foreground"
                  onClick={() => setAddingLink(true)}
                >
                  <PlusIcon aria-hidden />
                  Add link
                </Button>
              )}
            </div>
            {group.length > 0 && (
              <ul className="divide-y divide-border/60 overflow-hidden rounded-lg border border-border/60">
                {group.map((output) => (
                  <li key={output.url}>
                    <div className="flex items-center pr-1">
                      <div className="min-w-0 flex-1">
                        <TicketOutputLink
                          output={output}
                          pullRequestStatus={pullRequestStatuses.get(output.url)}
                        />
                      </div>
                      {output.type === "artifact" && (
                        <TicketArtifactFilesControl projectId={projectId} output={output} />
                      )}
                    </div>
                    <TicketArtifactImage output={output} className="px-3 pb-3" />
                  </li>
                ))}
              </ul>
            )}
          </section>
        ) : null;
      })}
      {addingLink && links && (
        <LinkDialog
          description="It shows under this ticket's Attachments, or under Pull requests for a pull request."
          onCancel={() => setAddingLink(false)}
          onSubmit={async (url, title) => {
            await links.attach(url, title);
            setAddingLink(false);
          }}
        />
      )}
      <TicketError error={query.error} />
      {query.hasNextPage && (
        <Button
          variant="ghost"
          size="sm"
          loading={query.isFetchingNextPage}
          onClick={() => void query.fetchNextPage()}
        >
          More attachments
        </Button>
      )}
    </div>
  );
}

function useProjectFileInfo(url: string) {
  return useQuery({
    queryKey: ["project-file", url],
    queryFn: () => getProjectFile(url),
    // Only the app's own file paths have file details; a pull request or link URL has none.
    enabled: isProjectFilePath(url),
    staleTime: Infinity,
  });
}

/** Whether a ticket's file is also in the project's Files, with a way to add it. */
function TicketArtifactFilesControl({
  projectId,
  output,
}: {
  projectId: string;
  output: TicketOutput;
}) {
  const queryClient = useQueryClient();
  const file = useProjectFileInfo(output.url);
  if (!file.data) return null;
  return (
    <TicketFileFilesControl
      projectId={projectId}
      file={file.data}
      onChanged={(updated) => queryClient.setQueryData(["project-file", output.url], updated)}
    />
  );
}

// Raster types the content route serves inline; SVG stays a download.
const PREVIEW_IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/gif", "image/webp"]);

/** Inline preview for an image project file, such as a screenshot of a change working. */
function TicketArtifactImage({ output, className }: { output: TicketOutput; className?: string }) {
  const file = useProjectFileInfo(output.url);
  const type = file.data?.content_type?.split(";", 1)[0].trim().toLowerCase();
  if (output.type !== "artifact" || !type || !PREVIEW_IMAGE_TYPES.has(type)) return null;
  return (
    <div className={cn("w-fit max-w-full", className)}>
      <SessionImage
        path={output.url}
        alt={file.data?.title || file.data?.filename || "Screenshot"}
      />
    </div>
  );
}

/** The activity timeline's icon for an attached project file, by its type. */
function TicketArtifactEventIcon({ output }: { output: TicketOutput }) {
  const file = useProjectFileInfo(output.url);
  if (file.data?.kind === "link") return <LinkIcon aria-hidden className="size-3.5" />;
  return file.data ? (
    <WorkspaceFileIcon path={file.data.filename} mimeType={file.data.content_type} />
  ) : (
    <FileIcon aria-hidden className="size-3.5" />
  );
}

function TicketArtifactLink({ output, inline }: { output: TicketOutput; inline: boolean }) {
  const file = useProjectFileInfo(output.url);
  const [error, setError] = useState<string | null>(null);
  const name = file.data?.title ?? file.data?.filename ?? "Project file";
  const savedLink = file.data?.kind === "link" ? externalUrl(file.data.link_url) : null;
  if (savedLink && file.data) {
    return (
      <TicketExternalLink
        url={savedLink}
        name={name}
        detail={
          <>
            {`${linkLabel(savedLink)} · `}
            <FileUploadTime createdAt={file.data.created_at} />
          </>
        }
        inline={inline}
      />
    );
  }
  return (
    <button
      type="button"
      title={name}
      onClick={() => {
        setError(null);
        openProjectFile(output.url, file.data?.filename ?? "file").catch((reason: unknown) =>
          setError(reason instanceof Error ? reason.message : "Couldn't open the file"),
        );
      }}
      className={cn(
        "min-w-0 rounded-sm text-left text-foreground underline-offset-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
        inline
          ? "wrap-anywhere hover:underline"
          : "flex w-full items-center gap-3 p-3 transition-colors hover:bg-muted/40 focus-visible:ring-inset",
      )}
    >
      {!inline &&
        (file.data ? (
          <WorkspaceFileIcon
            path={file.data.filename}
            mimeType={file.data.content_type}
            className="size-4"
          />
        ) : (
          <FileIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
        ))}
      <span className={inline ? undefined : "min-w-0 flex-1"}>
        <span className={inline ? undefined : "block truncate text-sm font-medium"}>{name}</span>
        {!inline && (
          <span className="block text-sm text-muted-foreground">
            {error ??
              (file.data ? (
                <>
                  {`${formatBytes(file.data.bytes)} · `}
                  <FileUploadTime createdAt={file.data.created_at} />
                </>
              ) : (
                "Project file"
              ))}
          </span>
        )}
      </span>
    </button>
  );
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** A link to something kept elsewhere, such as a shared doc; it always opens in a new tab. */
function TicketExternalLink({
  url,
  name,
  detail,
  inline,
}: {
  url: URL;
  name: string;
  detail: ReactNode;
  inline: boolean;
}) {
  return (
    <a
      href={url.href}
      target="_blank"
      rel="noopener noreferrer"
      title={url.href}
      className={cn(
        "min-w-0 rounded-sm text-foreground underline-offset-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
        inline
          ? "wrap-anywhere hover:underline"
          : "flex items-center gap-3 p-3 transition-colors hover:bg-muted/40 focus-visible:ring-inset",
      )}
    >
      {!inline && <LinkIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />}
      {inline ? (
        name
      ) : (
        <span className="min-w-0 flex-1">
          {/* The arrow sits by the name, so it lines up whether or not "Add to Files" follows. */}
          <span className="flex min-w-0 items-center gap-1.5">
            <span className="truncate text-sm font-medium">{name}</span>
            <ExternalLinkIcon aria-hidden className="size-3 shrink-0 text-muted-foreground" />
          </span>
          <span className="block truncate text-sm text-muted-foreground">{detail}</span>
        </span>
      )}
    </a>
  );
}

function TicketOutputLink({
  output,
  inline = false,
  pullRequestStatus,
}: {
  output: TicketOutput;
  inline?: boolean;
  /** Live GitHub status; without it a PR reads as a plain link. */
  pullRequestStatus?: TicketPullRequestStatus;
}) {
  if (output.type === "artifact") return <TicketArtifactLink output={output} inline={inline} />;
  const url = externalUrl(output.url);
  if (!url) return null;
  if (output.type === "link") {
    const label = `${url.host}${url.pathname === "/" ? "" : url.pathname}${url.search}${url.hash}`;
    return (
      <TicketExternalLink url={url} name={label} detail={linkType(url) ?? "Link"} inline={inline} />
    );
  }
  const pullRequest = url.pathname.match(/^\/(.+)\/pull\/(\d+)(?:\/|$)/);
  const label = pullRequest
    ? `${pullRequest[1]} #${pullRequest[2]}`
    : `${url.host}${url.pathname === "/" ? "" : url.pathname}${url.search}${url.hash}`;
  return (
    <a
      href={output.url}
      target="_blank"
      rel="noopener noreferrer"
      title={output.url}
      className={cn(
        "min-w-0 rounded-sm text-foreground underline-offset-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
        inline
          ? "wrap-anywhere hover:underline"
          : "flex items-center gap-3 p-3 transition-colors hover:bg-muted/40 focus-visible:ring-inset",
      )}
    >
      {!inline && (
        <GitPullRequestIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
      )}
      <span className={inline ? undefined : "min-w-0 flex-1"}>
        <span className={inline ? undefined : "block truncate text-sm font-medium"}>{label}</span>
        {!inline &&
          (pullRequestStatus ? (
            <span className="mt-1 flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-sm text-muted-foreground">
              <TicketPullRequestPills status={pullRequestStatus} />
            </span>
          ) : (
            <span className="block text-sm text-muted-foreground">
              Pull request{pullRequest ? ` on ${url.host}` : ""}
            </span>
          ))}
      </span>
      {!inline && (
        <ExternalLinkIcon aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
      )}
    </a>
  );
}

/** The personas and people a comment cc'd, shown together under it. */
function commentMentions(payload: Record<string, unknown>): PersonaMention[] {
  return [
    ...payloadMentions(payload),
    ...payloadCc(payload).map((person) => ({ id: `user:${person.user_id}`, name: person.name })),
  ];
}

/** Opens another ticket in the panel, keeping the board's tab and filters. */
function RelatedTicketLink({ ticketId }: { ticketId: string }) {
  const [searchParams] = useSearchParams();
  return (
    <Link
      to={ticketPanelSearch(ticketId, searchParams)}
      className="text-foreground hover:underline"
    >
      View ticket
    </Link>
  );
}

function ActivityChange({ event }: { event: TicketEvent }) {
  if (event.kind === "created") return <>created this ticket</>;
  if (event.kind === "output") {
    const output = ticketOutputs([event])[0];
    return <>added {output ? <TicketOutputLink output={output} inline /> : "an output"}</>;
  }
  if (typeof event.payload.session_id === "string")
    return (
      <>
        {event.payload.action === "attach"
          ? "linked"
          : event.payload.action === "updated"
            ? event.payload.involvement
              ? "updated the role for"
              : "cleared the role for"
            : "unlinked"}{" "}
        <TicketSessionLink sessionId={event.payload.session_id} />
      </>
    );
  if (typeof event.payload.related_ticket_id === "string")
    return (
      <>
        {event.payload.action === "attach"
          ? "linked a related ticket"
          : "unlinked a related ticket"}{" "}
        <RelatedTicketLink ticketId={event.payload.related_ticket_id} />
      </>
    );
  if (event.payload.cleared_by_comment === true) return <>cleared Needs response by commenting</>;
  if (typeof event.payload.cleared_by_label === "string")
    return <>cleared Needs response by adding {event.payload.cleared_by_label}</>;
  const changes = event.payload.changes as Partial<ProjectTicket> | undefined;
  if (typeof changes?.owner_id === "string")
    return (
      <>
        made <PersonName userId={changes.owner_id} viewer={getCurrentUserId()} /> the owner
      </>
    );
  const stage = ticketEventStage(event);
  const fields = Object.keys(changes ?? {})
    .filter((field) => !stage || (field !== "stage_id" && field !== "status"))
    .map((field) => field.replaceAll("_", " "));
  return (
    <>
      {stage && (
        <>
          moved to <span className="font-medium text-foreground">{stage.name}</span>
        </>
      )}
      {fields.length > 0 && (
        <>
          {stage && "; "}
          updated {fields.join(", ")}
        </>
      )}
      {!stage && !fields.length && "updated the ticket"}
    </>
  );
}

function TicketActivity({ projectId, ticket }: { projectId: string; ticket: ProjectTicket }) {
  // Newest first where the server supports it: older pages load above the latest one.
  const query = useTicketActivity(projectId, ticket.id);
  const now = useNow();
  const viewerId = useViewerId();
  const projectSessionId = useProjectAgentSession(projectId).sessionId;
  const personaLookup = useProjectPersonaLookup(projectId);
  const events = query.events;
  const [searchParams] = useSearchParams();
  // Read once: the question the viewer came from the Inbox to answer.
  const [askPosition] = useState(() => parseAskPosition(searchParams.get(TICKET_ASK_PARAM)));
  const decisionForViewer =
    !!ticket.waiting_on?.question && needsWhom(ticket.waiting_on, viewerId)?.kind === "you";
  const activityRef = useRef<HTMLElement | null>(null);
  const { dividerPosition, dividerRef } = useTicketSeen({
    projectId,
    ticket,
    events,
    hasNextPage: query.hasNextPage,
    isFetching: query.isFetching,
    fetchNextPage: query.fetchNextPage,
    // The decision box at the top is what the viewer came to answer; stay there.
    scrollToNew: askPosition === null && !decisionForViewer,
    loadsOlder: query.loadsOlder,
  });
  const askTarget = useTicketAsk({
    askPosition,
    events,
    hasNextPage: query.hasNextPage,
    isFetching: query.isFetching,
    fetchNextPage: query.fetchNextPage,
    containerRef: activityRef,
    loadsOlder: query.loadsOlder,
  });
  const [showAgentNotes, setShowAgentNotes] = useState(false);
  const listRef = useRef<HTMLOListElement | null>(null);
  // Once the reader is inside the activity section, a loading page keeps their place.
  const keepPlace = useKeepPlaceWhenEarlierLoads(listRef, events[0]?.position, activityRef);
  const { fetchNextPage } = query;
  const loadEarlier = useCallback(() => {
    keepPlace();
    return fetchNextPage();
  }, [keepPlace, fetchNextPage]);
  if (!query.isPending && !query.error && !query.hasNextPage && events.length === 0) return null;
  const entries = groupAgentNotes(events);
  const hasAgentNotes = entries.some((entry) => Array.isArray(entry));
  const renderItem = (event: TicketEvent) => (
    <TicketActivityItem
      key={event.id}
      event={event}
      personaLookup={personaLookup}
      nowMs={now.getTime()}
      viewerId={viewerId}
      fallbackSessionId={projectSessionId}
      highlighted={event.position === askTarget}
    />
  );
  return (
    <section
      ref={activityRef}
      aria-label="Ticket activity"
      className="space-y-4 border-t border-border/60 pt-5"
    >
      <div className="flex items-center justify-between gap-3">
        <h3 className="text-[length:calc(var(--text-ui)+2px)] font-bold">Activity</h3>
        {hasAgentNotes && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="text-xs text-muted-foreground"
            aria-pressed={showAgentNotes}
            onClick={() => setShowAgentNotes(!showAgentNotes)}
          >
            {showAgentNotes ? "Hide agent notes" : "Show agent notes"}
          </Button>
        )}
      </div>
      {/* A failed earlier page shows its own retry line below. */}
      <TicketError error={query.isFetchNextPageError ? null : query.error} />
      {query.isPending && <Spinner aria-label="Loading activity" />}
      {query.loadsOlder && <ActivityPageLoader query={query} loadMore={loadEarlier} />}
      <ol ref={listRef}>
        {entries.map((entry) => {
          const group = Array.isArray(entry) ? entry : [entry];
          const divider =
            dividerPosition !== null &&
            group.some((event) => event.position === dividerPosition) ? (
              <TicketNewDivider dividerRef={dividerRef} />
            ) : null;
          return (
            <Fragment key={group[0].id}>
              {divider}
              {!Array.isArray(entry) || showAgentNotes ? (
                group.map(renderItem)
              ) : (
                <TicketAgentNotesFold
                  notes={entry}
                  personaLookup={personaLookup}
                  renderItem={renderItem}
                />
              )}
            </Fragment>
          );
        })}
      </ol>
      {/* Older servers page forwards from the oldest activity, so newer pages load below. */}
      {!query.loadsOlder && <ActivityPageLoader query={query} loadMore={query.fetchNextPage} />}
      {(query.hasNextPage || events.length > SUMMARY_MIN_EVENTS) && (
        <TicketHistorySummary projectId={projectId} ticketId={ticket.id} nowMs={now.getTime()} />
      )}
    </section>
  );
}

/**
 * Loads the next page of activity on its own as this edge of the list comes into view, so
 * there's nothing to click: earlier activity at the top, or on older servers, later activity at
 * the bottom. A failed page shows a retry line instead of loading again by itself.
 */
function ActivityPageLoader({
  query,
  loadMore,
}: {
  query: ReturnType<typeof useTicketActivity>;
  /** Loads the next page; for earlier activity, keeping the reader's place. */
  loadMore: () => unknown;
}) {
  const which = query.loadsOlder ? "earlier" : "more";
  // The panel's own scroll box clips this edge, so it is the observer's root; the margin then
  // starts the next page before the reader gets there. When the page scrolls, it stays null.
  const scrollBox = useRef<HTMLElement | null>(null);
  const failed = query.isFetchNextPageError;
  // One page loads by itself until the reader scrolls again, so a ticket opened with this edge
  // in view doesn't page through its whole history, and then refresh every page, on its own.
  const budget = useRef<AutoLoadBudget>({ scope: "activity", count: 0 });
  const [scrolls, setScrolls] = useState(0);
  const { sentinelRef, load } = useLoadMoreWhenVisible<HTMLDivElement>({
    hasMore: query.hasNextPage,
    isFetching: query.isFetching,
    fetchMore: loadMore,
    scrollRoot: scrollBox,
    budget,
    limit: 1,
    scopeKey: String(scrolls),
    paused: failed,
    pauseAfterError: true,
  });
  const { hasNextPage } = query;
  // Runs before the observer's effect, which reads the root.
  useLayoutEffect(() => {
    const sentinel = sentinelRef.current;
    scrollBox.current = sentinel && nearestScrollParent(sentinel);
  }, [sentinelRef, hasNextPage, failed]);
  useEffect(() => {
    if (!sentinelRef.current) return;
    const scroller: HTMLElement | Window = scrollBox.current ?? window;
    const allowAnother = () => {
      if (budget.current.count === 0) return;
      budget.current.count = 0;
      setScrolls((value) => value + 1);
    };
    scroller.addEventListener("scroll", allowAnother, { passive: true });
    return () => scroller.removeEventListener("scroll", allowAnother);
  }, [sentinelRef, hasNextPage, failed]);
  if (!query.hasNextPage) return null;
  if (failed)
    return (
      <p role="alert" className="flex items-center gap-2 text-sm text-muted-foreground">
        Couldn't load {which} activity.
        <Button variant="link" size="sm" className="h-auto p-0" onClick={() => load(false)}>
          Retry
        </Button>
      </p>
    );
  return (
    <div>
      <div ref={sentinelRef} aria-hidden className="h-px" />
      {/* Keyboard and screen-reader users reach the next page here; focusing it loads one. */}
      <button
        type="button"
        className="sr-only rounded-sm text-sm text-muted-foreground focus-visible:not-sr-only focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        onFocus={() => load(false)}
        onClick={() => load(false)}
      >
        Load {which} activity
      </button>
      {query.isFetchingNextPage && (
        <p role="status" className="flex items-center gap-2 text-xs text-muted-foreground">
          <Spinner aria-hidden className="size-3" />
          Loading {which} activity…
        </p>
      )}
    </div>
  );
}

/** Agent notes are written for the coordinator; the human sees them folded by default. */
function isAgentNote(event: TicketEvent): boolean {
  return (
    (event.kind === "comment" || event.kind === "execution") && event.payload.audience === "agents"
  );
}

/** Activity in order, with each run of consecutive agent notes collected into one array. */
function groupAgentNotes(events: TicketEvent[]): (TicketEvent | TicketEvent[])[] {
  const entries: (TicketEvent | TicketEvent[])[] = [];
  for (const event of events) {
    const last = entries.at(-1);
    if (!isAgentNote(event)) entries.push(event);
    else if (Array.isArray(last)) last.push(event);
    else entries.push([event]);
  }
  return entries;
}

function TicketAgentNotesFold({
  notes,
  personaLookup,
  renderItem,
}: {
  notes: TicketEvent[];
  personaLookup: ReturnType<typeof useProjectPersonaLookup>;
  renderItem: (event: TicketEvent) => ReactNode;
}) {
  const [open, setOpen] = useState(false);
  // Notes from a single session show that session's avatar; a mix keeps the generic one.
  const sessions = new Set(notes.map((note) => note.session_id));
  const onlySession = sessions.size === 1 ? (notes[0]?.session_id ?? null) : null;
  const persona = usePersonaForSession(onlySession, personaLookup);
  const label = `${notes.length} agent ${notes.length === 1 ? "note" : "notes"}`;
  return (
    <>
      <li className="relative flex min-w-0 gap-3 pb-4 last:pb-0 before:absolute before:top-6 before:bottom-0 before:left-3 before:w-px before:bg-border/60 last:before:hidden">
        <span className="relative flex size-6 shrink-0 items-center justify-center bg-background text-muted-foreground">
          {onlySession ? (
            <TicketSessionAvatar sessionId={onlySession} persona={persona} />
          ) : (
            <BotIcon aria-hidden className="size-3.5" />
          )}
        </span>
        <Button
          type="button"
          variant="link"
          size="sm"
          className="h-6 px-0 text-sm text-muted-foreground hover:text-foreground"
          aria-expanded={open}
          onClick={() => setOpen(!open)}
        >
          {open ? `Hide ${label}` : label}
        </Button>
      </li>
      {open && notes.map(renderItem)}
    </>
  );
}

function TicketNewDivider({ dividerRef }: { dividerRef: Ref<HTMLLIElement> }) {
  return (
    <li
      ref={dividerRef}
      data-testid="ticket-new-divider"
      className="flex scroll-mt-4 items-center gap-2 pb-4 text-xs font-semibold text-primary"
    >
      <span className="h-px flex-1 bg-primary/60" />
      New
      <span className="h-px flex-1 bg-primary/60" />
    </li>
  );
}

/** The completed ticket's plain-language result, pinned under the description and never folded. */
function TicketFinalUpdateSection({
  update,
  fallbackSessionId,
}: {
  update: TicketFinalUpdate;
  fallbackSessionId: string | null;
}) {
  return (
    <section
      aria-label="Final update"
      className="space-y-2 rounded-lg border border-border/60 bg-muted/30 px-3 py-2.5"
    >
      <h3 className="flex items-baseline justify-between gap-3 text-[length:calc(var(--text-ui)+2px)] font-bold">
        Final update
        <time
          className="shrink-0 text-sm font-normal text-muted-foreground tabular-nums"
          dateTime={new Date(update.created_at * 1000).toISOString()}
        >
          {absoluteTime(update.created_at * 1000)}
        </time>
      </h3>
      <TicketFileLinks sessionId={update.session_id ?? fallbackSessionId}>
        <TicketCommentBody body={update.text} />
      </TicketFileLinks>
    </section>
  );
}

function TicketActivityItem({
  event,
  personaLookup,
  nowMs,
  viewerId,
  fallbackSessionId,
  highlighted = false,
}: {
  event: TicketEvent;
  personaLookup: ReturnType<typeof useProjectPersonaLookup>;
  nowMs: number;
  viewerId: string | null;
  fallbackSessionId: string | null;
  /** The open question the viewer followed an Inbox link to. */
  highlighted?: boolean;
}) {
  const note = event.kind === "comment" || event.kind === "execution";
  const body = typeof event.payload.text === "string" ? event.payload.text : null;
  const outputImage =
    event.kind === "output" && event.payload.type === "artifact" ? ticketOutputs([event])[0] : null;
  const involvement =
    typeof event.payload.session_id === "string" && typeof event.payload.involvement === "string"
      ? event.payload.involvement
      : null;
  const agent = !!(event.session_id || event.agent_id);
  const personaName = usePersonaForSession(event.session_id, personaLookup);
  // An agent reads as its role, "for" the person whose login it runs under.
  const actor = event.session_id ? (
    <>
      <TicketSessionLink
        sessionId={event.session_id}
        showAgentName
        label={personaName ?? undefined}
      />
      <ActingFor userId={event.user_id ?? null} viewer={viewerId} />
    </>
  ) : event.user_id && !agent ? (
    <span className="text-foreground">
      <PersonName userId={event.user_id} viewer={viewerId} capitalize />
    </span>
  ) : (
    <span className="text-foreground">
      {agent ? "Agent" : "System"}
      {agent && <ActingFor userId={event.user_id ?? null} viewer={viewerId} />}
    </span>
  );
  const stage = ticketEventStage(event);
  const age = relativeTime(event.created_at * 1000, nowMs);
  // Routine changes such as stage moves read as a quiet line under the conversation.
  const quiet = !note && !body && !outputImage && !involvement && event.kind !== "output";
  return (
    <li
      data-ticket-event-position={event.position}
      data-ask-highlight={highlighted || undefined}
      data-quiet={quiet || undefined}
      className={cn(
        "relative flex min-w-0 gap-3 last:pb-0",
        quiet ? "pb-2" : "pb-4",
        "before:absolute before:top-6 before:bottom-0 before:left-3 before:w-px before:bg-border/60 last:before:hidden",
        highlighted &&
          "-mx-2 rounded-md bg-status-yellow/10 px-2 pt-2 ring-1 ring-status-yellow/40",
      )}
    >
      <span
        className={cn(
          "relative flex size-6 shrink-0 items-center justify-center bg-background text-muted-foreground",
          note && "rounded-full bg-muted",
          quiet && "opacity-70 [&_svg]:size-3",
        )}
      >
        {note && event.session_id ? (
          <TicketSessionAvatar sessionId={event.session_id} persona={personaName} />
        ) : note && personaName ? (
          <PersonaAvatar name={personaName} size="md" />
        ) : note ? (
          agent ? (
            <BotIcon aria-hidden className="size-3.5" />
          ) : event.user_id ? (
            <PersonAvatar userId={event.user_id} />
          ) : (
            <UserRoundIcon aria-hidden className="size-3.5" />
          )
        ) : stage ? (
          <TicketStageIcon stage={stage} />
        ) : event.kind === "output" ? (
          event.payload.type === "pull_request" ? (
            <GitPullRequestIcon aria-hidden className="size-3.5" />
          ) : event.payload.type === "artifact" ? (
            outputImage ? (
              <TicketArtifactEventIcon output={outputImage} />
            ) : (
              <FileIcon aria-hidden className="size-3.5" />
            )
          ) : (
            <LinkIcon aria-hidden className="size-3.5" />
          )
        ) : event.session_id ? (
          <TicketSessionAvatar sessionId={event.session_id} persona={personaName} />
        ) : event.user_id && !agent ? (
          <PersonAvatar userId={event.user_id} />
        ) : (
          <span aria-hidden className="size-1.5 rounded-full bg-muted-foreground/50" />
        )}
      </span>
      <div className="min-w-0 flex-1 space-y-2">
        <div
          className={cn(
            "flex items-start gap-3 leading-6 text-muted-foreground",
            quiet ? "text-xs" : "text-sm",
          )}
        >
          <div className="min-w-0 flex-1 wrap-anywhere">
            <span
              className={cn(
                note && "font-medium",
                quiet && "[&_.text-foreground]:text-muted-foreground",
              )}
            >
              {actor}
            </span>
            {note ? (
              event.payload.final === true ? (
                <span className="ml-2">Final update</span>
              ) : (
                event.kind === "execution" && <span className="ml-2">Work update</span>
              )
            ) : (
              <>
                {" "}
                <ActivityChange event={event} />
                <TicketSignOffClient payload={event.payload} />
              </>
            )}
          </div>
          <time
            className={cn("shrink-0 leading-6 tabular-nums", quiet ? "text-xs" : "text-sm")}
            dateTime={new Date(event.created_at * 1000).toISOString()}
            title={absoluteTime(event.created_at * 1000)}
          >
            {age === "now" ? "Just now" : `${age} ago`}
          </time>
        </div>
        {involvement && (
          <p className="text-sm leading-relaxed whitespace-pre-wrap wrap-anywhere text-muted-foreground">
            {involvement}
          </p>
        )}
        {outputImage && <TicketArtifactImage output={outputImage} />}
        {body && (
          <TicketFileLinks sessionId={event.session_id ?? fallbackSessionId}>
            {/* A person's pasted links can go to Attachments, so they don't scroll away. */}
            <MarkdownLinkActionContext.Provider value={note && !agent ? pinLinkAction : null}>
              <TicketCommentBody body={body} mentions={commentMentions(event.payload)} />
            </MarkdownLinkActionContext.Provider>
          </TicketFileLinks>
        )}
      </div>
    </li>
  );
}
