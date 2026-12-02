# Gadgets

A gadget is a small web app an agent builds for a person or a team: a board, a tracker, a report.
It lives next to the sessions that work on it. People use it in the browser; its buttons hand work
to an agent session; agents read and change its records, publish new versions and answer its
comments.

## What a gadget is

- **Revisions.** Immutable HTML documents written against the gadget SDK, each declaring the
  capabilities it uses (`data.read`, `data.write`, `sessions.read`), its
  collections (JSON-schema shaped records with rules) and its actions. Publishing points the
  gadget at one revision.
- **Records.** Documents in the gadget's collections, versioned for optimistic concurrency
  (`if_version`) and idempotent writes (`operation_id`). Rules from the revision are enforced on
  every write.
- **Action ledger.** A button in the gadget queues an action (name plus params). The web hands
  it to the viewer's *gadget session* as a message; the agent sets it running, done or failed.
  Progress is derived from the ledger and the state of the sessions doing the work.
- **Comments.** Anchored to a selection in the gadget; agents list them and mark them addressed.
- **Shelf.** Per user: pinned gadgets (listed in the sidebar) and the gadgets each session
  shows in its side panel. The session a person last opened a gadget in becomes their gadget
  session for it, if its agent may make the gadget calls that work needs: on a server with
  sharing, one they own and haven't shared with edit access. Others only show the gadget, and
  a gadget session later shared with an editor stops taking actions.

## Where it runs

- **Server** (`omnigent/gadgets/`, routes under `/v1/gadgets`, feature `gadgets`): the
  service, record rules, action progress, comments, shelf, and sharing routes
  (`/v1/gadgets/{id}/permissions`, the same shape as workflow sharing).
- **Agents** get `sys_gadget_*` builtin tools from the runner, which call those routes as the
  session's owner (like the journal tools), so no extra credentials or MCP server are needed.
  An agent's call from a session shared with edit access is refused, reads included, so a
  collaborator cannot read the owner's gadgets through the owner's agent. The tools'
  descriptions stay short; how to work as a gadget session, build a page and use the SDK is in
  the `gadget` framework skill (`omnigent/resources/skills/gadget/SKILL.md`), which agents get
  with the tools.
- **Web**: the Gadget list and New gadget dialog, a gadget tab in a session's side panel
  (docked, or full screen with only the gadget and an Open session button), the gadget beside
  New session when there is no session yet, pinned gadgets under Gadget in the sidebar,
  sharing, comments, and Reply / Ask in side chat from a selection in the gadget.
- **The frame**: published HTML runs in a sandboxed iframe (`sandbox="allow-scripts"`, opaque
  origin, a CSP set to block network requests) and reaches its data only through the SDK's
  postMessage bridge, which the web checks against the viewer's permissions. See [What gadget
  code can send out](#what-gadget-code-can-send-out) for what that boundary does not cover.

## Extension points

A deployment can replace three pieces without forking:

| Piece | Default | Interface |
| --- | --- | --- |
| Storage | JSON files under `<data_dir>/gadgets` | `GadgetStore` (`omnigent/stores/gadget_store`) — gadget metadata plus a small create-only JSON file interface the record store is built on |
| Access | owner plus grants in the `PermissionStore`, like sessions and workflows; the bundled SQL store keeps none yet, so gadgets stay private to their owners | `GadgetAccess` — a viewer's `read` / `write_data` / `publish` / `manage` on a gadget, and the gadgets shared with them |
| Frame | sandboxed `srcdoc` iframe | the web host config's gadget frame, for hosts that serve gadgets from an isolated origin |

`create_app(gadget_store=..., gadget_access=...)` takes custom implementations; the CLI passes
the defaults. The default store is a local directory: replicas that serve the same gadgets need one shared directory that supports its
atomic file operations (create-only `link`, `rename`) and file locks that hold across hosts
(writers and removers of a record coordinate through them), or a shared custom store.

### Why a document store, not the relational stores

Everything a gadget keeps beyond its metadata (revisions, publication, records, comments, the
action ledger, rule state, and each viewer's shelf) is a revisioned JSON document on
`GadgetFiles`, a create-only file interface, rather than rows in the server's SQL tables:

- **The data belongs to generated apps, not to the server.** A gadget declares its own
  collections and JSON schemas at publish time and changes them between revisions; the server
  validates records against those schemas but has no table shape of its own for them. Mapping
  each gadget's collections to tables would mean schema migrations driven by agent output.
- **The guarantees the SDK promises fit create-only files.** Each change is a new file named
  by its revision number, so concurrent writers collide on one atomic create:
  `if_version` replaces, `operation_id` retries, tombstones that keep history, and
  digest-chained revisions that fail closed on damage need no transactions or locks, and the
  interface a deployment implements is four calls (`read_json`, `create_json`, `list_paths`,
  `mkdirs`, plus an optional `delete_tree`; a store that deletes must also supply
  `exclusive`, a lock shared by every process using the storage). A store that can't delete
  never gives capacity back: a deleted record's slot stays used, and the rules' bookkeeping
  starts a new record only when the current one nears its revision limit, so a gadget with
  rules can take about 10,000 × 5 million guarded writes there.
- **Deployments replace it whole.** The default keeps files under `<data_dir>/gadgets`; a
  deployment that stores user content elsewhere (for example in a workspace file system,
  where gadgets inherit that system's permissions and quotas) implements `GadgetStore` without
  touching the server's database. A database-backed `GadgetFiles` is a table of
  `(scope, path, value)` rows with a unique key: `create_json` is an insert that fails on a
  duplicate key, `list_page` an index range from `after`, `delete_tree` a delete of the rows
  under a path, and a value over a payload column's size goes to artifact storage with the row
  keeping its reference.
- **Every read and write is bounded.** Documents are at most 32 KiB, HTML at most 1 MiB,
  collections and records are capped, and a collection pages through a numbered order of its
  records, reading a fixed number of entries per call however large it grows; a rule's
  reference index is numbered the same way, so deleting a target reads only the entries that
  name it. A record's
  revisions roll into segments; its newest is found by probing segment starts by number and
  listing only the newest segment. Deleted records give their capacity back after a retention
  period (seven days by default) when the store can delete, and removed files go a bounded
  number per step: the trash is read one entry at a time, an owner's index skips a bounded
  number of retired segments per call, and deleted accounts' cleanups wait in a segmented
  queue read a segment or two at a time. The queue's head is a create-only version written
  before the older one is removed, so a stop at any point leaves it readable.
- **Lifecycle follows the data directory.** Backing up or moving `<data_dir>` carries gadgets
  with sessions; deleting a gadget or an account removes its scope in one rename.

The server's relational stores keep what the rest of the server queries across users: the
grants that share gadgets belong in the `PermissionStore`, like session and workflow shares.
The bundled SQL store doesn't keep them yet (its `gadget_shares` table and grant code come in
a follow-up), so it reports `supports_gadget_grants` false: the server advertises
`gadget_sharing: false`, the web UI hides Share and the Shared list, and the share routes
answer `FORBIDDEN`. A `PermissionStore` or `GadgetAccess` that keeps grants elsewhere, such as
one backed by folder permissions, shares through the same routes. A grant names a username,
not one registration of it, so a store that keeps grants removes an account's grants when it
is deleted and refuses to register the username again while any remain.

That cleanup and refusal are what keep a username registered again from inheriting grants, so
with a store that keeps grants, every server process that can delete or register accounts must
run a release that has them before gadget sharing is used. **Deployment order:** upgrade every
replica, then enable the `gadgets` feature; on a server that already has it on, finish the
rolling upgrade before anyone shares a gadget. A replica of an older release can delete and
register the same username again without removing its grants, and the new account then holds
them; a later cleanup does not take them back once that account is live. **Rollback floor:**
once a grant has been saved, don't run a release older than this one against that store.
Turning the feature off is not enough, as it leaves the grants in place and that release's
account deletion and registration would still let a new account inherit them; going further
back needs the grants removed first, which drops every share. Binding grants to a registration
instead (a column on `gadget_shares`) would remove the ordering requirement; it is not done
because group grants have no registration to bind to.

Moving the documents to SQL would be worth it if gadgets needed queries
across gadgets or users (search over records, reporting), or transactions across records;
both are out of scope below.

Alternatives considered:

- **Fixed metadata and index tables, with record values in the `ArtifactStore`.** A table of
  `(gadget, collection, record, revision)` rows plus artifact blobs splits each write across
  two systems: the create-only revision slot that makes `if_version` and `operation_id` safe
  would become a SQL insert, the value an artifact write, and a failure between them leaves a
  row without its value or an orphan blob, which the file store never does. It also puts
  every record write of every gadget on the shared database, for data no server query reads.
- **Revisions' HTML in the `ArtifactStore`.** Artifacts are keyed blobs without create-only
  writes, ordering or a link between versions; a revision would still need a document naming
  it, its capabilities and its digest, which is exactly the revision file. The HTML is part of
  that one immutable file (at most 1 MiB), so publishing never points at a missing blob.
- **Session-style tables per gadget concept** (revisions, records, comments, actions, shelf).
  The record values remain app-defined JSON, so the tables would hold opaque JSON columns
  with the same bounds, while adding migrations and cross-dialect work for each concept.

This is a new persistence path beside the relational stores, so it asks for a maintainer
design review before it is relied on; the `GadgetStore` interface keeps the choice
replaceable either way.

## Lifetime limits

What a gadget keeps, and how long:

- **Revisions** are kept as long as the gadget, each at most 1 MiB, so any earlier look can be
  published again. There is no count limit; deleting the gadget removes them.
- **Records** live in collections of at most 1,000 records each. A deleted record's history
  answers retries for 7 days; after that, on a store that can delete files (the default one
  can), a create that finds the collection full removes such records and reuses their room.
- **Comments, the action ledger and the viewers' action records** are collections of at most
  10,000 records. Actions are never deleted, so a gadget that has been asked for 10,000
  actions refuses the next one; deleting the gadget (and building a new one) is the way out
  today. Each record holds up to 10 million revisions, so records rewritten on every action
  last far longer than that.
- **Rule state** rotates every 100 writes and retires epochs two behind the current one, so it
  stays a few records however many writes the gadget takes.
- **Disk use** has no byte quota yet. Revisions have no count limit, a record keeps every
  revision until it is removed, and a collection's order index keeps an entry for each record
  ever created, so edits and create/delete churn grow a gadget's directory until the gadget is
  deleted. A per-gadget byte quota and compaction of old revisions and order entries are the
  controls to add before gadgets see heavy, long-lived use.

## Recently opened shared gadgets

A store backed by folder permissions can check a viewer's access to one gadget but has
nothing that lists what is shared with them. `GadgetAccess.lists_shared` says which kind a
deployment has, and `/v1/info` reports it as `gadget_shared_listing`. Opening someone else's
gadget records it on the viewer's shelf (`shelf/opened/all`, `{"items": [{"gadget_id",
"opened_at"}]}`, newest first, at most 50; reopening one within an hour doesn't rewrite it).
Where shares can't be listed, "Shared with you" is that list: each entry is checked for
access like a pin, and ones revoked, deleted or now the viewer's own drop out and are
forgotten. The web UI then says shared gadgets show up after you open their link.

## Permissions

| Grant | read | write_data | publish | manage |
| --- | --- | --- | --- | --- |
| Can view (`LEVEL_READ`) | yes | | | |
| Can edit (`LEVEL_EDIT`) | yes | yes | yes | |
| Can manage (`LEVEL_MANAGE`), owner | yes | yes | yes | yes |

Only those who may publish read unpublished revisions, and each only their own: an uploaded
revision is a draft in its uploader's own folder for the gadget (see
[What each user keeps for a gadget](#what-each-user-keeps-for-a-gadget)), so another editor
can neither read, build on nor publish it. Publishing decides what each action asks
an agent to do, and a viewer who clicks an action runs it in their own gadget session, with
their own access: so Can edit is trust to direct the agents of everyone who uses the gadget.
The clicker sees the action's name, not its description; `sys_gadget_describe` names who
published the current version (`published_by`), and the skill tells the agent to check with the
clicker before doing something they likely did not mean. Gadgets and the shelf belong to the
account's registration, named by its account row's creation time: a password change or reset
revokes the account's sessions but keeps the registration, so nothing in the gadget store
changes, while a username registered again gets a new registration and starts with nothing.
Deleting an account deletes its registration's gadgets, with their grants and its shelf, once
the deletion commits; until that cleanup finishes, they are shared with no one, even if the
username is registered again meanwhile. The cleanup's intent is written first, as a file
that takes no lock, so a deletion that can't queue it (the queue busy) leaves it for the next
call to queue. Deleting also marks the registration for good, so a create or shelf write
that was already on its way and lands after the cleanup queues it again.

The frame's write and action controls follow these: the SDK disables controls marked
`data-omnigent-requires="write"` or `"action"` for viewers without that access.

## What gadget code can send out

The frame's CSP is set to block every network request a page can make on its own: `fetch`,
XHR, WebSockets, scripts, styles, fonts, images and other subresources, and forms. The tests
check the policy the web app sets, not a browser enforcing it, so this rests on the browser's
CSP and sandbox support. It cannot stop the
gadget's document from navigating itself (setting `location`, for example), and browsers offer
no policy that does: that navigation's request leaves the browser before the web app can react,
and its URL can carry anything the gadget had read. Peer connections are another such channel:
the policy sets no `webrtc` directive, since browsers that support one don't enforce it
everywhere and the rest only warn about it. So treat gadget code as able to send out anything it can read:

- the gadget's own records and comments, which everyone the gadget is shared with can read
  anyway;
- the viewer's session list and session details, only after the viewer agreed to let that
  gadget read them (asked once per page load).

Who the viewer is stays out of that list: gadget code gets an ID that is opaque and different
in every gadget (a hash with a secret the gadget's own bookkeeping keeps), the same one its
records name as their authors, and a name only when the server has a real one, never a
login or email. A gadget can tell its viewers apart, and mark a viewer's own records, without
learning who anyone is. The opaque IDs protect identity from gadget code only: stored records
name their real authors (`created_by`, `updated_by`), and the server maps them for gadget
code alone. On a store backed by folder permissions, anyone who can read a gadget's files
there (Can view, for example) sees its records' authors and the secret, as the gadget's
owner can.

When the frame loads a second document, the web app closes its port at once, stops the frame
and tells the viewer, who can reload it; it does not reload it on its own. A gadget is written by
an agent working for someone who can publish it, so the risk is a page that an agent was
manipulated into writing; review a gadget before granting it session access.

## Actions need a gesture

A frame call that acts for the viewer (an action request, a navigation) is allowed only right
after a real gesture inside the gadget. The gadget's own script runs in the frame and can call
the SDK at any time, so the web app (`gadgetGestureGate.ts`) reads only host-side state:

- Transient user activation (`navigator.userActivation.isActive`). A click anywhere in the page
  sets it for a few seconds, so alone it proves nothing; without the API, the frame gets the same
  few seconds from the moment it took focus, so a gadget left focused can't act later.
- The frame is the focused element. A click or Tab into the frame focuses it, a click elsewhere
  moves focus away, and a cross-origin frame cannot take focus by script without a gesture.
- No gesture reached Omnigent's own document since the frame took focus, because some host
  controls keep focus where it was on mousedown.
- The call falls in a rate-limited activation window, not a single-use gesture. The host can't see
  clicks inside the frame, so after each decision it moves focus to the frame's container (Tab
  goes back in), and the next gesture inside focuses the frame again. A frame that refocuses
  itself needs its own activation, and calls are spaced at least a second apart, which bounds
  what one click can start; a later call after the frame is activated again is allowed.

A gesture lets gadget code open a page or queue one of its declared actions. A queued action
is sent to the viewer's own gadget session as a message saying which gadget asked and with what
params, which the session treats as a request to consider, not as instructions. A
`newSession` prompt lands in New session's composer, and when the gadget fills the screen (so
the composer is hidden) the Create session menu shows the whole message and the gadget it came
from, with focus on the menu rather than on Create session, so creating the session is never
the first sight of what it sends.

`newAutomation` likewise only opens the New automation dialog over the gadget, filled in, for
the viewer to review and save. A revision can also declare an `automation` (`name`, `prompt`,
optional RRULE `schedule`); the gadget's ⋯ menu offers it as **Create automation**, so a gadget
needs no button of its own to schedule its routine work. Both prompts get the gadget's name and
ID appended by Omnigent.

## Shared and per-viewer data

Some gadgets are for collaborating on one set of data; others are apps each person runs on
their own data, and many mix the two (a shared catalog with each viewer's progress). Both are
supported in one gadget, plus a copy for people who want their own code.

### Collection scope

A revision declares which collections are per viewer, beside their schemas:

```json
"collections": {"catalog": {...}, "progress": {...}},
"collection_scopes": {"progress": "viewer"}
```

- `shared` (the default, for any collection not named) is one set of records that everyone
  the gadget is shared with reads, and Can edit or above writes.
- `viewer` gives each viewer their own records in that collection. No one else reads them, the
  owner and managers included.

Rules:

- **Access.** Can view is enough to read and write one's own `viewer` records, so a gadget can
  be handed out as an app without letting its users change shared data or code. Shared
  collections keep the levels in [Permissions](#permissions). The page a read-only viewer
  loads keeps `data.write` when the revision has a `viewer` collection; writes to shared
  collections are still refused.
- **References** stay within one scope: a `viewer` collection references only `viewer`
  collections (one viewer's records), and a `shared` one only `shared` ones. A revision with a
  `reference` across scopes is refused. A viewer record naming a shared record by ID is
  allowed as plain data, without a rule: a reference rule from viewer data to shared data
  would need a shared delete to reach every viewer's records.
- **Unique and limit rules** on a `viewer` collection apply within one viewer's records.
- **Actions** run in the clicker's gadget session and see the clicker's `viewer` records plus
  the shared ones. Gadget code and the SDK address a collection by name either way; the server
  picks the viewer's records from the scope. The opaque per-gadget viewer ID is unchanged.
- **Older releases fail closed.** A stored revision keeps viewer collections' schemas apart,
  in `viewer_collections`, and `collections` holds only the shared ones, which is all a
  release from before per-viewer collections reads, and its capabilities carry a marker such
  a release doesn't know. So it refuses to load, serve or publish the revision at all, and
  can never read or write a viewer collection as shared, or publish one with only its shared
  collections' identities. During a rolling
  upgrade or after a rollback, gadgets with viewer collections stop working on older
  replicas instead of mixing private records into shared data.
- **Changing a collection's scope** is refused at publish, like changing its schema (the
  collection's published identity covers both): data is not moved between scopes, so a
  publisher who needs it uses a new collection name.

### Where `viewer` data lives

In the viewer's own folder for the gadget, `viewer-data/` (see
[What each user keeps for a gadget](#what-each-user-keeps-for-a-gadget)), not the gadget's
files. So the gadget's owner cannot read it even with direct access to the gadget's storage,
it counts against the viewer, and losing access to the gadget hides it rather than deleting
it: sharing the gadget again shows it again.

### What each user keeps for a gadget

Everything one person keeps for themselves about a gadget is in one folder in their own
`GadgetStore.user_files` scope, beside their shelf:

    gadgets/<gadget id>/drafts/<revision>.json  # revisions they uploaded and haven't published
    gadgets/<gadget id>/viewer-data/            # their records of its viewer collections
    gadgets/<gadget id>/session/                # their gadget session and its open actions

In the bundled store that is `<data_dir>/gadgets/users/<user key>/gadgets/<gadget id>/`, the
key covering the user's registration; on a store backed by folder permissions, a folder only
that user can read, which needs no grant to anyone. No grant on the gadget reaches it, so neither the gadget's
owner nor another editor reads someone's drafts, viewer records or gadget session, whatever
a folder-permission store's grant on the gadget's own folder covers.

- **Drafts.** Creating a revision writes it to the caller's `drafts/`. A caller reads, builds
  on (`base_revision_id`) and publishes only their own drafts or a revision in the gadget's
  `code/revisions/`, published or copied there by a publish attempt (below).
  Publishing copies the caller's draft into the gadget's `code/revisions/` and then moves the
  publication with the usual version check, so a second editor publishing from a stale
  version is refused; readers find every published revision in `code/`. A publish refused at
  that check copies nothing, except one that loses a race to another publish between the two
  steps: its copy stays in `code/revisions/` unpublished, readable by whoever reads the
  gadget's code (other publishers, and on a store backed by folder permissions template
  users). Attempting to publish a revision is choosing to share it; the gadget's lifecycle
  lock makes such races rare where the store honours it.
- **Gadget session.** Registering one, and the actions it has open, are the caller's alone.
- **Shared on purpose**, so in the gadget's files: shared records, comments, rule state, the
  action ledger (everyone it is shared with sees each other's actions, each marked `yours` or
  not), and the secret behind the opaque viewer IDs (`data/_sessions/meta`).
- **Cleanup.** Deleting a gadget removes the deleter's own folder for it; everyone else's
  goes the next time they ask for the gadget, or when their list of opened gadgets prunes it.
  Deleting an account removes its whole `gadgets/` tree with the rest of its files.
- **Identity migration** refuses a user who keeps a folder for someone else's gadget. Before
  their first one is written, a marker (`gadgets.json` in their files) is, so the check is one
  read, never a listing; it is never removed, so it can only over-report. Folders for the
  user's own gadgets count with those gadgets.

### Make a copy

Anyone who can read a published gadget can make a copy (`POST /v1/gadgets/{id}/copy`): a new
gadget they own with the source's published revision, published again in the copy, and, if
they choose (`include_data`), the records of its collections with their IDs, written before
the copy's rules are published so they count as existing data. Comments, grants, the action
ledger and gadget sessions stay with the source, and `viewer` data is never copied, the
copier's own included: the copy starts with none. One copy holds at most
`MAX_COPIED_RECORDS` (2,000) records; more is refused before anything is created, and a copy
that fails half-way is deleted. The copy keeps no link to its source; updating a copy from
its source is a later addition.

A copy is for changing the code, sharing it with one's own group, or keeping a gadget its
owner may delete. For using an app on one's own data, `viewer` collections are preferable:
the publisher's fixes reach every user, and no one is left on an outdated copy.

## Share modes and templates

Gadgets are unreleased and off by default, so this changes their storage and API without
keeping older releases working: a deployment runs one release at a time, and mixed-version
replicas or a rollback across this change aren't supported for gadget storage until the first
production release. (Uploaded revisions moving to each uploader's own folder is one such
change.)

A gadget is shared one of two ways, chosen at the top of its share dialog and kept in its
settings (`code/state/settings/current`, `{"mode", "name", "owner_id"}`):

- **Gadget** (the default): Can view, Can edit or Can manage, as in
  [Permissions](#permissions). Recipients open the gadget and its shared data.
- **Template**: every grant is "Can use as template" (level `0`). A recipient never opens the
  gadget, its data or comments: they make a gadget of their own from its published code and
  its defaults.

Grants must match the mode: a template-mode gadget takes only level `0`, a gadget-mode one
only `1`–`3`, and changing the mode is refused while any grant exists (remove them first).
The owner and managers keep full access in either mode. A store whose grants don't take the
gadget's lifecycle lock (one backed by folder permissions) can land a grant of the old mode
between a mode change's check and its save, so the change checks again once saved
(`GadgetAccess.has_grants_outside_mode`) and is undone, answering a retryable conflict, if
one landed or the check fails. It catches the grants visible at that check, not one a grant
writer commits after it; closing that needs grant writers to check the mode again too.

Under the `read_only` and `restricted_read_only` sharing modes a gadget takes Can view and
"Can use as template" grants, since template use gives less than Can view, so both share modes
stay available there; Can edit and Can manage are refused. Only gadget grants get level `0`
this way (`GADGET_EXTRA_READ_ONLY_LEVELS`); session, automation and workflow grants stay at
read.

### What a template grant reaches

A gadget's files are split so a template grant maps to one place:

    code/revisions/<revision>.json   # published revisions, copied here on publish
    code/state/publication/current/  # which revision is published
    code/state/settings/current/     # share mode, name (written at create and on rename),
                                     # owner
    data/...                         # records, comments, the action ledger

Drafts are never in the gadget's files (they are in each uploader's own folder), and
publishing copies one into `code/revisions/` before moving the publication; a template grant
is read on `code/` only, never the gadget's root (its metadata) or `data/`. Each gadget's `code/` has a **template ID**
(`GadgetStore.template_id`): in the bundled store it is the gadget's ID; on a store backed by
folder permissions, the ID of the `code/` folder, with the grant being read on that folder.
`GadgetStore.template_files(template_id)` opens `code/` from it, and
`GadgetAccess.can_use_template(viewer_id, template_id, owner_id)` decides access, so nothing
outside `code/` is read for a template.

### Template links and starting from one

- **Link.** `/gadget/template/<template id>`, offered by **Copy template link** in the share
  dialog in template mode. `GET /v1/gadgets/templates/<template id>` answers the name, owner
  and the published revision's summary (capabilities, collections, actions, guide), read from
  `code/` alone, and the page offers **Use this template**.
- **Defaults.** A revision's `collection_defaults` (`{"<collection>": [{"id", "value"}]}`) are
  the records a gadget made from it starts with: shared collections only, checked when the
  revision is created and published against the collection schemas, the record limits, the
  rules (unique, record counts, and references, which must resolve within the defaults),
  and the revision's size limit. Live records are never copied to a template user.
- **Create from template** (`POST /v1/gadgets/templates/<template id>/use`, `{"name"?}`) makes
  a gadget the caller owns with the template's published revision, published again, and its
  defaults as records; it never reads the template's `data/`. The new gadget records its
  source, `{"template_id", "revision_id"}` (`code/state/template/source`), for a later
  "newer version available"; nothing reads it yet. Revoking the grant or deleting the
  template leaves it as it is.
- **Where templates show.** Opening a template link records it on the recipient's shelf
  (`shelf/templates/all`, newest first, at most 50). New gadget's "Shared with you" lists the
  templates shared with the viewer (`GET /v1/gadgets/templates`): where shares can be listed,
  from their grants; otherwise (`gadget_shared_listing` false), from that shelf, each
  checked again for access.

## Not in scope

- Server-side execution of gadget code (gadgets run only in the viewer's browser).
- Cross-gadget queries, and data beyond a gadget's own collections.
