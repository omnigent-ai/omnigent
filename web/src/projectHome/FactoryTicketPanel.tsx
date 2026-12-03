// A ticket's detail beside the board: its description, open ask, linked sessions
// and activity. Editors edit, move and comment; everyone else reads.

import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type InfiniteData,
} from "@tanstack/react-query";
import { PencilIcon, XIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import { Textarea } from "@/components/ui/textarea";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  commentOnTicket,
  factoryKeys,
  getTicket,
  listTicketEvents,
  listTicketSessions,
  markTicketSeen,
  updateTicket,
  writeErrorMessage,
  type FactoryStage,
  type Ticket,
  type TicketEdit,
  type TicketEvent,
} from "@/lib/factoryApi";
import { Link } from "@/lib/routing";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import type { LanePage } from "./FactoryTicketBoard";

const CHANGED_FIELDS: Record<string, string> = {
  title: "title",
  description: "description",
  labels: "labels",
  related_ids: "related tickets",
  stage_id: "stage",
};

export function FactoryTicketPanel({
  projectId,
  ticketId,
  stages,
  canEdit,
  onClose,
}: {
  projectId: string;
  ticketId: string;
  stages: FactoryStage[];
  canEdit: boolean;
  onClose: () => void;
}) {
  const ticket = useQuery({
    queryKey: factoryKeys.ticket(projectId, ticketId),
    queryFn: () => getTicket(projectId, ticketId),
  });
  useMarkSeen(projectId, ticketId, ticket.data?.last_position);
  const title = ticket.data?.title ?? "Ticket";
  const editor = useTicketEditor(projectId, ticketId);
  return (
    <section
      aria-label={title}
      data-testid="factory-ticket-panel"
      className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-[16px] border bg-background"
    >
      <header className="flex shrink-0 items-start gap-2 border-b px-4 py-3">
        {canEdit && editor.editing && !ticket.isError ? (
          <Input
            aria-label="Title"
            form={editor.formId}
            value={editor.title}
            maxLength={160}
            autoFocus
            disabled={editor.writePending}
            className="min-w-0 flex-1 font-medium"
            onChange={(event) => editor.setTitle(event.target.value)}
          />
        ) : (
          <h2 className="flex min-h-8 min-w-0 flex-1 items-center font-medium break-words">
            {title}
          </h2>
        )}
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label="Close ticket"
          className="text-muted-foreground"
          onClick={onClose}
        >
          <XIcon />
        </Button>
      </header>
      <div className="flex min-h-0 flex-1 flex-col gap-5 overflow-y-auto p-4">
        {ticket.isPending ? (
          <Spinner className="size-5 text-muted-foreground" aria-label="Loading ticket" />
        ) : ticket.isError ? (
          <div role="alert" className="flex flex-col items-start gap-2 text-sm">
            <span className="text-muted-foreground">Couldn’t load this ticket.</span>
            <Button variant="outline" size="sm" onClick={() => void ticket.refetch()}>
              Try again
            </Button>
          </div>
        ) : (
          <>
            <TicketDetails ticket={ticket.data} stages={stages} canEdit={canEdit} editor={editor} />
            <LinkedSessions projectId={projectId} ticketId={ticketId} />
            <TicketActivity projectId={projectId} ticketId={ticketId} canEdit={canEdit} />
          </>
        )}
      </div>
    </section>
  );
}

/** Marks the ticket read up to its latest activity, and drops its unread dot on the board. */
function useMarkSeen(projectId: string, ticketId: string, lastPosition: number | undefined) {
  const queryClient = useQueryClient();
  useEffect(() => {
    if (lastPosition === undefined) return;
    markTicketSeen(projectId, ticketId, lastPosition)
      .then(() => {
        queryClient.setQueriesData<InfiniteData<LanePage>>(
          { queryKey: [...factoryKeys.board(projectId), "lane"] },
          (data) =>
            data && {
              ...data,
              pages: data.pages.map((page) => ({
                ...page,
                unread: page.unread.filter((id) => id !== ticketId),
              })),
            },
        );
      })
      // A read marker that doesn't stick leaves the dot; the ticket still reads fine.
      .catch(() => undefined);
  }, [projectId, ticketId, lastPosition, queryClient]);
}

/** A write to the ticket that refreshes it and the board, with its refusal kept for display. */
function useTicketWrite<TVariables>(
  projectId: string,
  ticketId: string,
  write: (variables: TVariables) => Promise<unknown>,
  onDone?: (variables: TVariables) => void,
) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: write,
    onSuccess: (_result, variables) => {
      void queryClient.invalidateQueries({ queryKey: factoryKeys.ticket(projectId, ticketId) });
      void queryClient.invalidateQueries({ queryKey: factoryKeys.board(projectId) });
      onDone?.(variables);
    },
  });
}

function WriteError({ error }: { error: unknown }) {
  return (
    <p role="alert" className="text-sm text-destructive">
      {writeErrorMessage(error)}
    </p>
  );
}

function useTicketEditor(projectId: string, ticketId: string) {
  const formId = useId();
  const [editing, setEditing] = useState(false);
  const editButtonRef = useRef<HTMLButtonElement>(null);
  const wasEditing = useRef(false);
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const edit = useTicketWrite(
    projectId,
    ticketId,
    (changes: TicketEdit) => updateTicket(projectId, ticketId, changes),
    () => setEditing(false),
  );
  const changeStage = useTicketWrite(projectId, ticketId, (stageId: string) =>
    updateTicket(projectId, ticketId, { stage_id: stageId }),
  );
  const writePending = edit.isPending || changeStage.isPending;
  useEffect(() => {
    if (editing) wasEditing.current = true;
    else if (wasEditing.current && !writePending) {
      if (document.activeElement === document.body) editButtonRef.current?.focus();
      wasEditing.current = false;
    }
  }, [editing, writePending]);
  return {
    formId,
    editButtonRef,
    editing,
    setEditing,
    title,
    setTitle,
    description,
    setDescription,
    edit,
    changeStage,
    writePending,
    start: (ticket: Ticket) => {
      setTitle(ticket.title);
      setDescription(ticket.description);
      edit.reset();
      setEditing(true);
    },
  };
}

function TicketDetails({
  ticket,
  stages,
  canEdit,
  editor,
}: {
  ticket: Ticket;
  stages: FactoryStage[];
  canEdit: boolean;
  editor: ReturnType<typeof useTicketEditor>;
}) {
  const {
    formId,
    editing,
    setEditing,
    title,
    description,
    setDescription,
    edit,
    changeStage,
    writePending,
  } = editor;
  const stage = stages.find((candidate) => candidate.id === ticket.stage_id);
  function save(event: FormEvent) {
    event.preventDefault();
    if (canEdit && title.trim() && !writePending) edit.mutate({ title: title.trim(), description });
  }
  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
        {canEdit ? (
          <Select
            value={ticket.stage_id}
            disabled={writePending}
            onValueChange={(value) => changeStage.mutate(value)}
          >
            <SelectTrigger aria-label="Stage" size="sm">
              <SelectValue>{stage?.name ?? ticket.stage_id}</SelectValue>
            </SelectTrigger>
            <SelectContent position="popper" side="bottom" align="start">
              {stages.map((candidate) => (
                <SelectItem key={candidate.id} value={candidate.id}>
                  {candidate.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        ) : (
          <Badge variant="outline">{stage?.name ?? ticket.stage_id}</Badge>
        )}
        {ticket.requested_by && <span>Requested by {ticket.requested_by}</span>}
        <SessionUpdatedLabel updatedAt={ticket.updated_at} />
        {canEdit && !editing && (
          <Button
            ref={editor.editButtonRef}
            variant="outline"
            size="sm"
            className="ml-auto"
            disabled={writePending}
            onClick={() => editor.start(ticket)}
          >
            <PencilIcon /> Edit
          </Button>
        )}
      </div>
      <section aria-label="Description" className="flex flex-col gap-2">
        <h3 className="text-sm font-medium text-muted-foreground">Description</h3>
        {canEdit && editing ? (
          <form id={formId} onSubmit={save} className="flex flex-col gap-3">
            <Textarea
              aria-label="Description"
              value={description}
              maxLength={3000}
              rows={6}
              disabled={writePending}
              onChange={(event) => setDescription(event.target.value)}
            />
            <div className="flex justify-end gap-2">
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={writePending}
                onClick={() => setEditing(false)}
              >
                Cancel
              </Button>
              <Button type="submit" size="sm" disabled={!title.trim() || writePending}>
                {edit.isPending ? "Saving…" : "Save"}
              </Button>
            </div>
          </form>
        ) : (
          <p className="text-sm whitespace-pre-wrap">
            {ticket.description || <span className="text-muted-foreground">No description</span>}
          </p>
        )}
      </section>
      {edit.isError && <WriteError error={edit.error} />}
      {changeStage.isError && <WriteError error={changeStage.error} />}
      {ticket.ask && (
        <div className="rounded-lg border border-status-yellow/40 bg-status-yellow/10 p-3 text-sm">
          <p className="font-medium">Waiting on a person</p>
          <p className="whitespace-pre-wrap">
            {ticket.ask.question ?? `Needs ${ticket.ask.reason}`}
          </p>
        </div>
      )}
    </div>
  );
}

function LinkedSessions({ projectId, ticketId }: { projectId: string; ticketId: string }) {
  const sessions = useInfiniteQuery({
    queryKey: [...factoryKeys.ticket(projectId, ticketId), "sessions"],
    queryFn: ({ pageParam }) => listTicketSessions(projectId, ticketId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
  });
  function retrySessions() {
    if (sessions.isFetchNextPageError) void sessions.fetchNextPage();
    else void sessions.refetch();
  }
  const links = sessions.data?.pages.flatMap((page) => page.data) ?? [];
  if (sessions.isError && links.length === 0) {
    return (
      <div role="alert" className="text-sm text-muted-foreground">
        Couldn’t load linked sessions.
        <Button variant="ghost" size="xs" onClick={retrySessions}>
          Try again
        </Button>
      </div>
    );
  }
  if (links.length === 0) return null;
  return (
    <section aria-label="Linked sessions" className="flex flex-col gap-1.5">
      <h3 className="text-sm font-medium text-muted-foreground">Linked sessions</h3>
      <ul className="flex flex-col gap-1 text-sm">
        {links.map((link) => (
          <li key={link.session_id}>
            <Link
              to={`/c/${encodeURIComponent(link.session_id)}`}
              className="underline-offset-2 hover:underline"
            >
              {link.involvement || "Open session"}
            </Link>
          </li>
        ))}
      </ul>
      {sessions.isError && (
        <div role="alert">
          Couldn’t load more linked sessions.
          <Button variant="ghost" size="xs" onClick={retrySessions}>
            Try again
          </Button>
        </div>
      )}
      {sessions.hasNextPage && (
        <Button
          variant="ghost"
          size="xs"
          className="self-start"
          disabled={sessions.isFetchingNextPage}
          onClick={() => void sessions.fetchNextPage()}
        >
          {sessions.isFetchingNextPage ? "Loading…" : "Load more linked sessions"}
        </Button>
      )}
    </section>
  );
}

function actorName(event: TicketEvent): string {
  if (event.session_id) return "An agent";
  return event.user_id ?? "You";
}

/** What an activity entry did, in a few words. */
export function eventSummary(event: TicketEvent): string {
  const payload = event.payload;
  switch (event.kind) {
    case "created":
      return "filed the ticket";
    case "comment":
      return payload.audience === "agents" ? "commented for agents" : "commented";
    case "ask":
      return "asked for a person";
    case "updated": {
      const stage = payload.stage as { name?: unknown } | undefined;
      if (typeof stage?.name === "string") return `moved it to ${stage.name}`;
      const changes = payload.changes;
      const fields = Object.keys(typeof changes === "object" && changes !== null ? changes : {});
      return fields.length > 0
        ? `changed the ${fields.map((field) => CHANGED_FIELDS[field] ?? field).join(", ")}`
        : "updated the ticket";
    }
    default:
      return `added ${event.kind}`;
  }
}

function TicketActivity({
  projectId,
  ticketId,
  canEdit,
}: {
  projectId: string;
  ticketId: string;
  canEdit: boolean;
}) {
  const events = useInfiniteQuery({
    queryKey: [...factoryKeys.ticket(projectId, ticketId), "events"],
    queryFn: ({ pageParam }) => listTicketEvents(projectId, ticketId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
  });
  const [text, setText] = useState("");
  const comment = useTicketWrite(
    projectId,
    ticketId,
    (body: string) => commentOnTicket(projectId, ticketId, body),
    (posted) => setText((current) => (current.trim() === posted ? "" : current)),
  );
  function post(event: FormEvent) {
    event.preventDefault();
    if (text.trim()) comment.mutate(text.trim());
  }
  const entries = events.data?.pages.flatMap((page) => page.data) ?? [];
  return (
    <section aria-label="Activity" className="flex flex-col gap-3">
      <h3 className="text-sm font-medium text-muted-foreground">Activity</h3>
      {events.isError && <p className="text-sm text-muted-foreground">Couldn’t load activity.</p>}
      <ol className="flex flex-col gap-3 text-sm">
        {entries.map((entry) => (
          <li key={entry.id} data-testid="factory-ticket-event" className="flex flex-col gap-1">
            <span className="text-muted-foreground">
              <span className="text-foreground">{actorName(entry)}</span> {eventSummary(entry)} ·{" "}
              <SessionUpdatedLabel updatedAt={entry.created_at} />
            </span>
            {entry.kind === "comment" && typeof entry.payload.text === "string" && (
              <p className="rounded-md bg-muted/40 p-2 whitespace-pre-wrap">{entry.payload.text}</p>
            )}
            {entry.kind === "ask" && typeof entry.payload.question === "string" && (
              <p className="whitespace-pre-wrap">{entry.payload.question}</p>
            )}
          </li>
        ))}
      </ol>
      {events.hasNextPage && (
        <Button
          variant="ghost"
          size="xs"
          className="self-start text-muted-foreground"
          disabled={events.isFetchingNextPage}
          onClick={() => void events.fetchNextPage()}
        >
          {events.isFetchingNextPage ? "Loading…" : "Show newer activity"}
        </Button>
      )}
      {canEdit && (
        <form onSubmit={post} className="flex flex-col gap-2">
          <Textarea
            aria-label="Comment"
            placeholder="Add a comment"
            value={text}
            maxLength={2000}
            rows={3}
            onChange={(event) => setText(event.target.value)}
          />
          {comment.isError && <WriteError error={comment.error} />}
          <Button
            type="submit"
            size="sm"
            className="self-end"
            disabled={!text.trim() || comment.isPending}
          >
            {comment.isPending ? "Posting…" : "Comment"}
          </Button>
        </form>
      )}
    </section>
  );
}
