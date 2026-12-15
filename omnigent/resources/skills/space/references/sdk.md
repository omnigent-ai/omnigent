# Space SDK reference

Read this before writing a page's script. `window.omnigent` is defined before the page's scripts run;
`await window.omnigent.connect()` resolves to the client, and repeated calls share one. Every promise
rejects with an `OmnigentError`: check `window.omnigent.isOmnigentError(error)`, then read `error.code`.

The declarations below are the public types in `web/src/spaces/sdk/omnigentSdkTypes.ts`, without their
comments. A test keeps them identical to that file, so this reference changes with the SDK. Pages are
plain JavaScript; the types show the signatures.

## Declarations
### Records and collections

```ts
export type JsonValue =
  null | boolean | number | string | JsonValue[] | { [key: string]: JsonValue };

export interface OmnigentDocument<T extends JsonValue = JsonValue> {
  id: string;
  value: T;
  version: string;
  createdAt: string;
  updatedAt: string;
  createdBy: string;
  updatedBy: string;
}

export interface OmnigentDeletedDocument {
  id: string;
  version: string;
  deleted: true;
}

export interface OmnigentListPage<T extends JsonValue = JsonValue> {
  items: OmnigentDocument<T>[];
  nextCursor: string | null;
}

export interface OmnigentCallOptions {
  signal?: AbortSignal;
  timeoutMs?: number;
}

export interface OmnigentMutationOptions extends OmnigentCallOptions {
  idempotencyKey?: string;
}

export interface OmnigentCreateOptions extends OmnigentMutationOptions {
  id?: string;
}

export interface OmnigentConditionalOptions extends OmnigentMutationOptions {
  ifVersion: string;
}

export type OmnigentWatchStatus = "loading" | "live" | "reconnecting" | "stale";

export interface OmnigentWatchSnapshot<T extends JsonValue = JsonValue> {
  status: OmnigentWatchStatus;
  items: OmnigentDocument<T>[];
  nextCursor: string | null;
  updatedAt: string | null;
  error: OmnigentError | null;
  cached?: boolean;
}

export interface OmnigentWatchOptions {
  intervalMs?: number;
  limit?: number;
}

export interface OmnigentDisposable {
  dispose: () => void;
}

export interface OmnigentCollection<T extends JsonValue = JsonValue> {
  readonly name: string;
  get: (id: string, options?: OmnigentCallOptions) => Promise<OmnigentDocument<T> | null>;
  list: (
    page?: { limit?: number; cursor?: string | null },
    options?: OmnigentCallOptions,
  ) => Promise<OmnigentListPage<T>>;
  create: (value: T, options?: OmnigentCreateOptions) => Promise<OmnigentDocument<T>>;
  replace: (
    id: string,
    value: T,
    options: OmnigentConditionalOptions,
  ) => Promise<OmnigentDocument<T>>;
  delete: (id: string, options: OmnigentConditionalOptions) => Promise<OmnigentDeletedDocument>;
  watch: (
    listener: (snapshot: OmnigentWatchSnapshot<T>) => void,
    options?: OmnigentWatchOptions,
  ) => OmnigentDisposable;
}
```
### Context, sessions and navigation

```ts
export interface OmnigentClientContext {
  app: { id: string; name: string };
  revisionId: string;
  viewer: { id: string; displayName: string | null };
  permissions: { writeData: boolean; writeOwnData?: boolean; publish: boolean };
  preview: boolean;
}

export type OmnigentPendingInput = Readonly<SpacePendingInputItem>;

export type OmnigentSessionItem = Readonly<SpaceViewerSession>;

export interface OmnigentSessionListPage {
  items: OmnigentSessionItem[];
  nextCursor: string | null;
}

export type OmnigentTicketItem = Readonly<SpaceTicket>;

export type OmnigentTicketStage = Readonly<SpaceTicketStage>;

export interface OmnigentTicketSummary {
  stages: OmnigentTicketStage[];
}

export interface OmnigentTicketListPage {
  items: OmnigentTicketItem[];
  nextCursor: string | null;
}

export interface OmnigentPendingInputChipOptions {
  label?: string;
  alwaysShow?: boolean;
  onError?: (error: OmnigentError) => void;
  onClose?: (result: { answered: boolean }) => void;
}

export interface OmnigentProjectTickets {
  summary: (options?: OmnigentCallOptions) => Promise<OmnigentTicketSummary>;
  list: (
    params?: { stageId?: string; limit?: number; cursor?: string },
    options?: OmnigentCallOptions,
  ) => Promise<OmnigentTicketListPage>;
}

export interface OmnigentTickets {
  readonly canRead: boolean;
  readonly canReadProjects: boolean;
  summary: (options?: OmnigentCallOptions) => Promise<OmnigentTicketSummary>;
  list: (
    params?: { stageId?: string; limit?: number; cursor?: string },
    options?: OmnigentCallOptions,
  ) => Promise<OmnigentTicketListPage>;
  forProject: (projectId: string) => OmnigentProjectTickets;
}

export interface OmnigentSessions {
  readonly canList: boolean;
  list: (
    params?: { limit?: number; after?: string },
    options?: OmnigentCallOptions,
  ) => Promise<OmnigentSessionListPage>;
  pendingInput: (options?: OmnigentCallOptions) => Promise<{ items: OmnigentPendingInput[] }>;
  onPendingInputChange: (
    listener: (
      items: readonly OmnigentPendingInput[],
      change: { readonly answeredSessionIds: readonly string[] },
    ) => void,
    onError?: (error: OmnigentError) => void,
  ) => () => void;
  showPendingInput: (
    sessionId: string,
    options: { anchor: Element } & OmnigentCallOptions,
  ) => Promise<{ answered: boolean }>;
  pendingInputChip: (
    sessionId: string,
    options?: OmnigentPendingInputChipOptions,
  ) => HTMLButtonElement;
}

export type OmnigentNavigationDisplay = SpaceNavigationDisplay;

export interface OmnigentNavigation {
  newSession: (
    params?: { prompt?: string; display?: OmnigentNavigationDisplay },
    options?: OmnigentCallOptions,
  ) => Promise<{ opened: true }>;
  openSession: (
    sessionId: string,
    options?: OmnigentCallOptions & { display?: OmnigentNavigationDisplay },
  ) => Promise<{ opened: true }>;
  newAutomation: (
    params: { name: string; prompt: string; schedule?: string; display?: "tab" | "page" },
    options?: OmnigentCallOptions,
  ) => Promise<{ opened: true }>;
  openUrl: (url: string, options?: OmnigentCallOptions) => Promise<{ opened: true }>;
}
```
### Actions

```ts
type OmnigentWatchListener = (snapshot: OmnigentActionWatchSnapshot) => void;

export interface OmnigentActionReceipt {
  actionId: string;
  id: string;
  delivery: "sent" | "starting" | "merged";
  watch: (
    listener: (snapshot: OmnigentActionWatchSnapshot) => void,
    options?: { intervalMs?: number },
  ) => OmnigentActionWatch;
}

export interface OmnigentActionProgress {
  id: string;
  status: string;
  reason: string | null;
  action: string | null;
  params: { [key: string]: JsonValue } | null;
  summary: string | null;
  sessionId: string | null;
  sessionIds: string[];
  requestedAt: string | null;
}

export interface OmnigentActionWatchSnapshot {
  status: OmnigentWatchStatus;
  items: OmnigentActionProgress[];
  action: OmnigentActionProgress | null;
  updatedAt: string | null;
  error: OmnigentError | null;
}

export interface OmnigentActionWatch extends OmnigentDisposable {
  refresh: () => void;
}

export interface OmnigentAgent {
  request: (
    action: string,
    params?: { [key: string]: JsonValue },
    options?: OmnigentMutationOptions,
  ) => Promise<OmnigentActionReceipt>;
  progress: (
    actionIds?: string[],
    options?: OmnigentCallOptions,
  ) => Promise<{ items: OmnigentActionProgress[] }>;
  watch: OmnigentWatch;
  starting: () => boolean;
  onStarting: (listener: (starting: boolean) => void) => () => void;
}

export interface OmnigentWatch {
  (
    listener: OmnigentWatchListener,
    options?: { actionIds?: string[]; actionId?: string; intervalMs?: number },
  ): OmnigentActionWatch;
  (actionId: string, listener: OmnigentWatchListener): OmnigentActionWatch;
  (listener: OmnigentWatchListener, actionId: string): OmnigentActionWatch;
  (receipt: OmnigentActionReceipt, listener: OmnigentWatchListener): OmnigentActionWatch;
}
```
### Client and errors

```ts
export type OmnigentRequirement = "write" | "own-write" | "action";

export interface OmnigentClient {
  readonly context: OmnigentClientContext;
  readonly capabilities: readonly SpaceCapability[];
  hasCapability: (capability: SpaceCapability) => boolean;
  can: (requirement: OmnigentRequirement) => boolean;
  data: {
    collection: <T extends JsonValue = JsonValue>(name: string) => OmnigentCollection<T>;
  };
  tickets: OmnigentTickets;
  sessions: OmnigentSessions;
  navigation: OmnigentNavigation;
  agent: OmnigentAgent;
  ui: {
    readonly colorScheme: "light" | "dark";
    blockedReason: (requirement: OmnigentRequirement) => string | null;
    readonly visible: boolean;
    onVisibilityChange: (listener: (visible: boolean) => void) => () => void;
  };
  dispose: () => void;
}

export interface OmnigentError extends Error {
  readonly name: "OmnigentError";
  readonly code: SpaceWireErrorCode;
  readonly retryable: boolean;
  readonly operationId?: string;
  readonly requestId?: string;
}

export interface OmnigentSdk {
  readonly version: 1;
  connect: (options?: { timeoutMs?: number }) => Promise<OmnigentClient>;
  isOmnigentError: (error: unknown) => error is OmnigentError;
}
```

### Protocol types

The SDK imports these from the space protocol; they are declared here so the reference is complete.

```ts
export type SpaceCapability = "data.read" | "data.write" | "sessions.read" | "tickets.read";

export const SPACE_NAVIGATION_DISPLAYS = ["tab", "panel", "page"] as const;

export type SpaceNavigationDisplay = (typeof SPACE_NAVIGATION_DISPLAYS)[number];

export type SpacePendingInputKind = "question" | "permission" | "other";

export interface SpacePendingInputItem {
  sessionId: string;
  kind: SpacePendingInputKind;
  count: number;
  since: number;
}

export interface SpaceViewerSession {
  id: string;
  title: string;
  status: string;
  harness: string | null;
  agentName: string | null;
  createdAt: number | null;
  updatedAt: number | null;
  unread: boolean;
  needsInput: boolean;
  backgroundWork: boolean;
}

export interface SpaceTicket {
  id: string;
  number: number | null;
  title: string;
  stageId: string;
  needsInput: boolean;
  updatedAt: number;
  assignee: SpaceTicketAssignee | null;
  ownedByViewer: boolean;
  ownerKey: string | null;
}

export interface SpaceTicketAssignee {
  id: string;
  name: string;
}

export interface SpaceTicketStage {
  id: string;
  name: string;
  outcome: "done" | "cancelled" | null;
  count: number | null;
  more: boolean;
}

export type SpaceErrorCode =
  | "INVALID_ARGUMENT"
  | "NOT_FOUND"
  | "CONFLICT"
  | "PERMISSION_DENIED"
  | "UNAUTHENTICATED"
  | "UNSUPPORTED"
  | "UNAVAILABLE"
  | "DEADLINE_EXCEEDED"
  | "CANCELLED"
  | "RESOURCE_EXHAUSTED"
  | "REVISION_CHANGED"
  | "DATA_LOSS"
  | "CONSTRAINT_VIOLATION"
  | "DISPOSED"
  | "INTERNAL";

export type SpaceWireErrorCode = SpaceErrorCode | (string & Record<never, never>);
```

## Behaviour

- **Watching a collection.** `watch` re-reads the first page when its collection changes. Outside changes show
  within about 30 s while the page is idle and within about 3 s while an agent action the page watches is open or
  for two minutes after a change, and each watch re-reads about every five minutes (with jitter) while visible. Your own writes re-read an initialized watch's
  collection at once; a watch still on its first read picks the write up with that read. While the page is off screen or its tab is hidden, nothing is read; it catches up when shown again.
  `intervalMs` (default 2000, at least 1000) is the polling cadence on hosts without change checks. It calls the
  listener with `loading`, then `live`. A `live` snapshot marked `cached: true` is the page an earlier
  load read: show it at once, and let the fresh read replace it. Do not create or change records because
  something is missing from it. After failed reads `status` is `reconnecting` or `stale`, and the last items stay.
  `watch` is not an async iterator.
- **Live push.** When the server's push stream covers the space, changes arrive as they happen and the periodic
  change checks stop. On each (re)connect the stream sends a snapshot of every watched collection's first records,
  by ID and version. A watch re-reads only when its own first page differs from that snapshot, and it keeps
  showing its current records while it waits. A change notice names the records that moved, and a watch re-reads
  only when one of them differs from what it shows. While push is live, no watch runs a periodic safety read; the
  snapshot on each reconnect is what reconciles a change whose notice was lost. If push drops or is not
  supported, the checks resume at their usual cadence and each watch re-reads at least every 5 minutes. Nothing
  changes for your code.
- **Writes.** `replace` replaces the whole value, it does not merge. `ifVersion` is the record's `version`; a
  stale one fails with `CONFLICT`. Mutations are never `retryable`. To retry a write whose outcome is unknown
  (`DEADLINE_EXCEEDED`, or `UNAVAILABLE`), pass `idempotencyKey: error.operationId`: the server returns the
  original result instead of applying the change twice. A fresh key is used per call by default.
- **Requesting an action.** `agent.request(action, params)` asks the viewer's space session to carry out an action
  the revision declares. It needs a click inside the app and Can edit access (`PERMISSION_DENIED` otherwise). It
  resolves with a receipt: `delivery` is `sent`, `starting` (the viewer is starting their space session), or
  `merged` (the same action with the same params was still open, and `actionId` is that one). Retry an unknown
  outcome with `idempotencyKey: error.operationId`; the first receipt comes back even after the action finished.
- **Following actions.** `agent.progress(actionIds?)` reads up to 20 actions, or the viewer's 10 most recent when
  none are named. `agent.watch` polls progress (default `intervalMs` 3000, and at least 30 s apart while no action
  is open) and calls its listener with each snapshot, starting with `loading`. It does not poll while the page is off
  screen. Name the actions to follow in options (`{ actionIds: [...] }` or
  `{ actionId }`), or as an argument: `watch(actionId, listener)`, `watch(listener, actionId)` or
  `watch(receipt, listener)`. Without any, it follows the viewer's recent actions, so a reloaded space shows them
  again. Find an action by `id` in `items`; `action` is that item when exactly one action is watched.
- **Action statuses.** `pending`: requested, not delivered to the space session yet. `queued`: delivered, the
  session is busy or has not started. `running`. `needs_input`: a session doing the work waits for the viewer.
  `done`, `failed`, `cancelled`: how the agent reported it ended. `finished_unreported`: its sessions stopped
  without a report. `interrupted`: a session failed or went offline (`reason` says which). `not_found`. Keep a
  spinner only for `pending`, `queued`, `running` and `needs_input`; treat any other status as ended. After a
  `sent` or `merged` receipt, the SDK reports an older `pending` snapshot as `queued` for a bounded time
  after the receipt.
- **Session starting.** While the viewer's space session is being created, requests are refused with
  `UNAVAILABLE`, and the SDK holds clicks on controls marked `data-omnigent-requires="action"`. Show "Starting
  session…" while `agent.starting()` is true; `agent.onStarting(listener)` reports each change and returns an
  unsubscribe function. When creation ends, active action watches report `loading` and refresh before the state
  clears, including when that refresh fails; `loading` can keep the previous items.
- **Permissions.** `client.can(requirement)` and `client.ui.blockedReason(requirement)` tell the page what this
  viewer may do. `write` changes shared records. `own-write` changes only the viewer's own records of a per-viewer
  collection, which anyone who can view the space may do (`context.permissions.writeOwnData`). `action` runs a
  declared action. Controls marked `data-omnigent-requires` are disabled for people without that access, with the
  reason shown.
- **Sessions.** `client.sessions` needs the `sessions.read` capability: `canList` is false without it, and calls
  then fail with `UNSUPPORTED`. The first call asks the viewer to allow it; Allow is remembered in the viewer's browser
  for this space, across new versions when the viewer owns it and for this version only when they don't, so the
  question usually comes once. Don't allow lasts
  for the page load, and Not now fails only that call. `onPendingInputChange` reports a failed
  start through its `onError`; nothing retries it, so call it again to retry. Its listener's second argument,
  `change.answeredSessionIds`, names the sessions the viewer answered since the last report; a session that only
  left the loaded window is not among them. Use `pendingInputChip(sessionId, options)`
  to render a clickable "Needs approval" / "Needs answer" chip that opens Omnigent's answer popover beside itself,
  rather than hand-rolling static badges.
- **Tickets.** `client.tickets` reads the Factory project whose Home tab shows this space, as the viewer. It needs
  the `tickets.read` capability. A call without a project works only while the space is that project's Home. When
  `canRead` is false and the call names no project (the space was opened on its own, or in a session's side panel),
  calls fail with `UNSUPPORTED`; name a project with `forProject` (below) or show the page as needing a project's Home
  instead of retrying. `summary()` lists the stages in board order with each one's `id`,
  `name`, `outcome` (`done` or `cancelled` on an end stage, else null) and `count`. `count` is null when the server
  could not count, and `more` is true when the server stopped counting at its cap. `list({ stageId, limit, cursor })` returns a page of
  tickets, newest first, each with `id`, `number` (or null), `title`, `stageId`, `needsInput` and `updatedAt` (Unix
  seconds), `assignee` (the Factory role the ticket is assigned to, or null; a retired role still counts, and a
  free-text assignee is never shared), `ownedByViewer` (true when the viewer owns the ticket) and `ownerKey`. An
  `ownerKey` groups tickets by owner without naming the owner: within one project, equal keys mean the same owner
  (keys from two projects say nothing about each other), and the key is stable
  only until the space reloads, so do not store it in records. Tickets carry no description, comments, labels or
  owner identity. Pass `nextCursor` as `cursor` to continue. Identical reads share a result for about 5 seconds, so
  poll at a few seconds or more.
  The viewer is asked before the first ticket call; the call
  waits for the answer. Allow is remembered in the viewer's browser for this space and project, across new versions
  when the viewer owns the space and for this version only when they don't, so the question usually comes once. Don't allow lasts for the page load: every
  later ticket call fails with `PERMISSION_DENIED` and nothing is read. Closing the prompt with Not now fails only that
  call, and the next call asks again. While the project's Home tab is not on screen, a ticket call fails with `UNAVAILABLE` and reads nothing, with
  no prompt. `UNAVAILABLE` also covers server errors (502, 503, 504 and other 5xx) and network failures, so
  it does not tell the page why. Do not tell the viewer the tab is hidden; say the board could not be reached
  and offer Retry. Call again when `client.ui.onVisibilityChange` reports the page is shown (see Visibility); on a
  host without it, retry on a short backoff. Treat `PERMISSION_DENIED` as the viewer's
  choice, not a fault, and show a message that the space needs their allowance.
- **Other projects' tickets.** `client.tickets.forProject(projectId)` returns `summary(options)` and `list(params,
  options)` for that project, with the same results as above, from any space with `tickets.read`, not only a project's
  Home. `client.tickets.canReadProjects` is true when the space has that capability and the host can read named
  projects. There is no call that lists the viewer's projects, so the space must get a project's ID from its own code
  or data, for example an ID the agent wrote into the space. `forProject` throws `INVALID_ARGUMENT` at once for an ID
  that is not 1 to 128 characters of letters, digits, `_`, `.`, `:` or `-`, or that is `.` or `..`. The viewer is asked about each project
  separately, the first time the space reads it. The prompt names the project, and Allow, Don't allow and Not now work
  as they do for the Home project. A page load asks about at most five named projects; a sixth is refused without a
  prompt. A project that does not exist, or that the viewer cannot see, is refused with `PERMISSION_DENIED` and the
  same message as a declined prompt, without a prompt. If the project can't be looked up in time, the call fails with
  `UNAVAILABLE`; call again. While the space is off screen (its panel closed, or kept running in the background), a ticket call
  for a project fails with `UNAVAILABLE` and reads nothing, as it does for the Home project.
- **Visibility.** `client.ui.visible` is false while Omnigent keeps the page off screen or its browser tab is
  hidden. `client.ui.onVisibilityChange(listener)` calls `listener(visible)` each time that changes, never for
  a repeat of the same state, and returns a function that stops it. A listener that throws affects nothing else.
  The SDK already holds its own watches and polls while hidden and resumes them on show; use the event for
  your own reads, for example to read tickets again at once when shown. Hosts older than this API lack both
  members, so check before use: `if (typeof client.ui.onVisibilityChange === "function") { ... }` and
  otherwise keep a retry timer.
- **Navigation.** Each navigation call must follow a click inside the app. `display` is `tab` (the default), `page`
  (this tab, with Back returning to the app), or `panel` (beside this app, for `newSession` and `openSession` only).
  `newSession`'s prompt is a draft the viewer reads before sending. `newAutomation` always opens the create dialog.
  `openUrl(url)` opens any external `https:` URL (without embedded credentials) in a new browser tab with
  `noopener,noreferrer`; non-`https:` schemes and relative URLs are refused.
- **Errors.** `error.code` is one of `SpaceWireErrorCode`: `CONFLICT`, `NOT_FOUND`, `PERMISSION_DENIED`,
  `INVALID_ARGUMENT`, `UNSUPPORTED`, `UNAVAILABLE`, `DEADLINE_EXCEEDED`, `REVISION_CHANGED` and others. Treat an
  unknown code as a generic failure. `REVISION_CHANGED` means a new version was published: reload the page. Keep
  `error.requestId` out of messages shown to people.

### Showing a write before it is saved

A `create` resolves only once the server has saved the record, and a watch's `items` change on its next read,
so a page that renders only `items` shows nothing while the create runs. Keep each create the page has started
in a map keyed by an id the page chooses, and render `items` plus the pending entries, marked as saving
(`omni-working`, per `references/design.md`):

```js
const pending = new Map(); // key -> { value, saved, seen }
let latest = null;
function render() {
  const rows = latest ? latest.items.map((doc) => ({ ...doc.value, id: doc.id })) : [];
  for (const [key, entry] of pending) {
    // Once the watch shows the record, its row comes from items.
    if (latest && latest.items.some((doc) => doc.id === key)) {
      entry.seen = true; // the entry is dropped once the create has resolved as well
      if (entry.saved) pending.delete(key);
      continue;
    }
    rows.push({ ...entry.value, id: key, saving: !entry.saved });
  }
  drawRows(rows);
}
ideas.watch((snapshot) => {
  latest = snapshot;
  // A saved entry the watch has not shown is dropped at the first live snapshot after the
  // resolve: that read can predate the record, and the SDK's follow-up read then shows it.
  if (snapshot.status === "live" && !snapshot.cached) {
    for (const [key, entry] of pending) if (entry.saved && !entry.seen) pending.delete(key);
  }
  render();
});
function newKey() {
  const bytes = new Uint8Array(8);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}
async function addIdea(title, key = newKey(), idempotencyKey = undefined) {
  if (pending.has(key)) return; // a write for this id is already under way (a second click on Retry)
  pending.set(key, { value: { title }, saved: false, seen: false });
  render();
  try {
    await ideas.create({ title }, idempotencyKey ? { id: key, idempotencyKey } : { id: key });
    const entry = pending.get(key);
    entry.saved = true;
    if (entry.seen) pending.delete(key); // the watch already has the record
  } catch (error) {
    pending.delete(key);
    // The retry reuses the id, the value and the failed call's operation id, so it cannot add the record twice.
    showError("Could not add " + JSON.stringify(title) + ": " + error.message, () =>
      addIdea(title, key, error.operationId),
    );
  }
  render();
}
```

- Pass that key as `id` on `create` so the saved record can be matched to its entry; without it the server
  derives the id from the operation id, so the page cannot know it in advance. The server keeps ids of lowercase
  letters, digits, `_` and `-` (starting with a letter or digit), at most 64 characters. Build the key from
  `crypto.getRandomValues`: `crypto.randomUUID()` is defined only in a secure context, and a space page runs
  wherever the app does, including self-hosts over plain `http`.
- The create resolves with the saved document, whose `version` later edits need; do not edit a record whose
  create has not resolved. The example covers `create` only. For a `replace`, allow one pending write per record:
  keep its row's edit controls disabled while it is pending, show the pending value in place of the record's row,
  and drop the entry when the call fails, when the watched `version` differs from the one this write started
  from, or when the watch no longer has the record.
- A saved entry the watch has not shown is dropped at the first `live` snapshot without the `cached` flag after
  the resolve, or when the watch shows the record, whichever comes first. The SDK re-reads the collection once its
  own write resolves, so that snapshot follows unless the read fails (`reconnecting` or `stale`) or the watch has
  stopped; until then the row stays. A read already under way at the resolve can predate the record, so the row
  can disappear for one read until the SDK's follow-up read shows it. Once that snapshot arrives, the row does not
  stay for a record that is gone or outside the watched first page (at most 100 records).
- On rejection, drop the entry and show the error with a retry, so the page never shows a write that was not
  saved. The retry repeats the same call (the original `id` and value) with `idempotencyKey: error.operationId`,
  so a write whose outcome was unknown is not applied twice; the replay is looked up per record, so calling
  `addIdea(title)` again would generate a new `id` and add another record.
- Do not seed records from the watch listener: a listener that calls `create` whenever `snapshot.items` is empty
  creates over and over. The first snapshot is `loading` with empty `items`, a failed first read arrives as
  `reconnecting` or `stale` with empty `items`, and while a create is unresolved the watch keeps showing an
  empty list until its next read. Seed once, after the first `live` snapshot without the `cached` flag (a cached
  page can be out of date, so do not act on it), and never while a create is pending.
- The client allows at most 8 calls in flight at once (reads and actions included) and refuses more with
  `RESOURCE_EXHAUSTED`. A page that can start many writes at once — a bulk add, or fast repeated clicks — should
  send them one after another or a few at a time, and treat that code as retry later.
