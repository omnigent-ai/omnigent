# Factory project Config

Factory projects with explicit beta availability show Config beside Board.
Board stays the default. Config reads existing settings and bounded
identity/share pages. Owners and Managers can edit **Ticket kinds**.
The project owner edits **Approvals** in Config. The Lead can change kinds and
approvals with `work_rules_set`. Adding kinds, custom approvals without chosen
approvers, and approval conditions applies directly, as does editing kind start
instructions or ungated kind names. Other approval changes, new built-in approvals
or approvals with chosen approvers, and renaming, removing or reusing the name of a
kind an approval references become proposal cards only the owner can accept.

## Sub-features

- `session-prompt-answer`: the project's live router uses `session_prompt_answer`
  for a role or child prompt, including runners on other machines connected to the
  same replica. The tool does not check consent; projects state any owner-approval
  rule in their router's instructions. Answers use one-time payloads, record router
  attribution in the session, and log only IDs, action and delivery outcome.
  Cross-replica answering needs host-routed transport, which is not enabled by
  the default production plane constructor. Unsupported transports fail closed.
  Claude SDK question, MCP form and permission waiters belong to the harness scaffold;
  router answers are refused with instructions to hand those prompts to a person.
  Delivery uses an absolute wall-clock deadline across the source, receiver and
  runner, with no skew correction. Keep clocks synchronized: skew plus transit
  and authorization time must fit the remaining 10 s admission budget. An ahead
  clock can refuse early; a behind clock can admit after the source's deadline.
  The 15 s client timeout does not compensate for clock skew.

- `navigation`: `tab=rules` selects Config. Its seven sections are Mandate (the
  default), Stages, Ticket kinds, Approvals, Agent teams, Ownership & access, and Advanced. The
  `rules_section` values are `mandate`, `stages`, `kinds`, `approvals`, `team`, `people`, and
  `advanced`; the legacy `tools` value opens Advanced, and absent/unknown values
  select Mandate. There is no Project tools tab. View and section links push
  normal browser history and preserve unrelated query parameters. Old
  `tab=summary` links show Board.
  Ticket search in the board controls row leaves Config for Board, removes `tab`
  and Config's side chat (`session`), and keeps the other URL parameters, including
  an open ticket and its chat. Board then brings back its own side chat.
- `mounted-state`: Board stays mounted; Config contents mount on the first
  Config visit and then stay mounted. Desktop switches retain ticket/chat, unsent
  chat messages, ticket drafts and board scroll. Phone ticket overlays
  cover the main view. Config scroll is retained per project and section.
  The last view (Home, Board or Config) and ticket/session panel are remembered per viewer
  and project. Arriving on the bare project URL, initially or by an in-app link (not Back
  or Forward), opens straight onto them, the Board never showing first. Each view keeps its
  own side chat (such as the Lead's), which returns when the viewer switches back to that
  view or comes back to the project on it. A closed panel is forgotten for its view only.
- `contents`: Only the selected section is visible. Mandate shows the agent
  instructions; Stages shows the stages/review stage; Ticket kinds shows optional kinds and start guidance. Approvals shows approval rules. Agent teams shows reviewers and routing.
  Ownership & access shows the caller's access and, for Managers/owners, a bounded,
  scrolling list of people and their permission levels. Load more access requests
  the next page of up to 100 people; Share opens the existing sharing dialog;
  Advanced holds Session defaults: Managers pick Default model and Default effort
  from dropdowns filled from the project agent's model list and its supported
  levels, or every level when those aren't known. A saved value the lists lack
  still shows. With no model list available to the viewer, the model dropdown
  says so and offers only Agent default and the saved model.
  Config does not infer effective sign-off policy
  or product approvers; unsupported fields are explicitly unavailable.
  Invalid stored work rules are shown as needing owner repair, separately from an
  older server that does not return work rules.
- `team`: Roles, router and ordered reviewers use identities pages of at most 100,
  loaded explicitly, with no per-row requests. Unloaded names use IDs. Full role
  instructions stay in Team.
- `role-placement`: In Team → Edit team (or a role's No session entry) →
  Agent & model, Team shows the assigned agent (or Project default) and its
  effective harness separately, plus the permission mode when available.
  The owner's Agent picker also edits the harness; only the owner can change
  the permission mode. Picking an agent with a different effective harness resets
  Model, Effort and Permission mode to Project default, or to a supported mode
  when that harness requires an explicit choice. Plan → Codex resets to Project
  default. Picking another agent on the same harness preserves these values. The owner
  can inherit the default or remove an unsupported mode with
  **Remove permission_mode**. Picking the project's agent default preserves an
  explicit role mode when the effective harness stays the same. Placement repair clears a stale harness
  override or pins the replacement agent's native harness when a different
  concrete project harness would take over. It preserves compatible owner
  modes and rejects an incompatible mode without changing the saved role.
  On pi-native, this picker and Project settings' **Default permission mode**
  offer only **Ask before Pi’s changes** (Omnigent's `ask` mode), and only when
  `/v1/harnesses` declares Pi's `factory_role_modes` entry. An older server
  declares none, so they offer no Pi mode and a Pi role doesn't start there.
  Human Managers choose the project's
  placement or another active role's placement on an owner-owned host, and an
  authorized project, role or server agent. Server agents load in pages of at most
  100 with an explicit Load more agents control. Role-derived placements and agents
  load through Load more role choices, using the indexed identity cursor. Unsaved
  selections and pending saves disable Start session. Saves recheck access and resources,
  reject stale settings with Reload. Owner permission picker choices and observed
  downgrades survive reconnects; observed escalations apply only to the live session.
  A changed configured permission mode applies at the next initialization when it
  belongs to the session's harness and narrows its stored mode. Use the session's
  permission picker to widen its mode. Other settings apply at the next start. Unset agents
  inherit the server default. Project placement stays owner-only; saving never
  starts a session or moves a running one. Older servers show an unsupported message.
  On phones, open Team from the project tool picker, then the same Edit team or
  No session entry. See the Team entry points in [Sessions](sessions.md).
- `access`: Own access comes from settings. Only Managers/owners request shares;
  only owners see board readers when returned. Readers with unresolved names show
  `Loading project name…` during Retry or while fetching without a complete successful
  result; `<id> (name not loaded)` after a failed or truncated scan, or before any scan;
  `Unavailable project` after a complete, successful scan, including its background
  refreshes. Expand **Project ID** on these rows to see the full ID. These are not product-approver roles.
- `copy-url`: Copy URL in Ownership & access copies a shareable project link with
  `tab=rules&rules_section=people`, not an open ticket or chat. A successful copy
  shows "Link copied"; a failed copy shows "Couldn't copy the link" with the URL
  for manual copying. Copying a link does not grant access.
- `dialogs`: Mandate, team/routing and access edits need Manager. Stage editing
  needs Editor, with review-stage changes still owner-only. Project settings is
  owner-only here, including the sandbox **Repository** editor. Config opens Share
  from Ownership & access. Agent teams shows the routing summary above the team editor.
  Config hosts the existing Stages, project settings and dedicated Mandate
  dialogs. The header also opens the Mandate dialog.
- In **Config → Approvals**, choose **Add approval** or **Edit** on a saved rule.
  Name the approval. Use **+ Add** in **Conditions** to select one or more kinds, active stages, a requester
  and label filters. Match a label by name or include its exact value. Suggestions
  come from recent tickets. Without label-filter support, **Risk** replaces **Labels**.
  On older servers returning format-2 work rules, approvals and ticket kinds are read-only.
  Their saved Optional and Paused states remain visible; update the server to edit them.
  Sign-offs, `needs-human` and `waiting` are reserved.
  A ticket must meet every filter in a group, with any
  selected kind and any selected stage. Empty stage selections match any stage.
  A stage an approval uses cannot be removed or made an end stage until the owner
  clears its approval references. **+ Add OR group** adds another way to match. No filters
  means all tickets. Choose whether to ask before starting or before completing.
  With stages selected, **Ask before starting** means when entering that stage, before
  work there starts; **Ask before completing** means before leaving that stage.
  Every format-3 approval is active. Optional, Paused and **Save and activate** are gone from editing.
  **Save** writes one change and **Cancel** discards it. **Delete** requires confirmation and retains history.
  Owners can preview the software development template when no approvals are configured.
  Select approvals to see which ticket kinds **Apply template** will create. Existing
  kinds and their instructions are preserved.
- **Approvals** on a ticket shows applicable rules and recorded decisions.
  Conditions follow the current ticket stage and labels. A filter never changes who can edit
  a label. If edits make a rule stop matching, its decision stays recorded and
  applies again when the ticket matches, unless the decision is withdrawn or reset.
  With built-in sharing, owners select **Approvers** by role or named Editor or Manager.
  Remove a selection with its ×. Any selected
  person can sign. Commit rules require the full reviewed SHA. The signer or owner
  can withdraw. Ticket edits preserve decisions. Policy changes reset the affected
  rule and membership changes reset all configured decisions. Unconfigured custom
  approvals remain owner-only.
  Landing guidance does not block Done or confer permission to merge.
- Owners and Managers can add kinds by name, edit a kind inline or choose **Delete**
  after clearing its approval references. When **Ticket kinds** is empty, preview the
  software development template to add selected kinds with suggested start guidance.
  Guidance is editable after import. Applying the template leaves approvals unchanged.
- `refusals`: An identities 401/403/404 hides cached Config values and latches an unavailable
  state until reload. Sharing refusals hide only cached shared access and refresh
  the caller's access; an unsupported sharing route also hides only shared access. Other
  read failures hide their source's values and allow retry.
- `gates`: Factory/beta off means no Config view or new read. Roster/share reads
  start only while Config is active. Opening Config writes nothing. The Team and
  Files tools stay beside the board; Files and its close preserve
  replacement-navigation and folder behavior.

## How to get to it (user POV)

The project router reads a role or child's `pending_elicitations` with
`sys_session_get_info`, keeping the prompt's target session, elicitation ID and
`generation`. It calls Factory `session_prompt_answer` with those IDs and an action.
Question accepts include `content`. The tool does not check consent; put any
owner-approval rule in the router's instructions. Check the returned delivery
outcome and the session's router attribution. Structured outcome logs contain only
IDs, action and outcome. Refresh pending prompts after a conflict.

Open an enabled Factory project and select Config. Choose a section in Config's
navigation, or use Copy URL in Ownership & access to share that section. A row of
the Lead's team card in chat opens that role in Agent teams, read-only below Manager,
with **Back** above the content returning to that chat (its tooltip names it), in any Config section.
Under **Ticket kinds**, owners and Managers can choose **Edit** on a row or **Add kind**. Switch views with an
unsent ticket comment or chat message, then return: the open panel and draft remain.
Use ticket search in the board controls row to return to matching tickets on Board.
In the Lead's chat, ask the Lead to change kinds or approvals. A change that needs the
owner shows its proposal card there, with **Accept** for the owner and **Dismiss** for Managers.

When both `factory` and `spaces` are enabled and the server reports `home_space_id`,
the project owner can open **⋯ → Home space** to link or remove one of their non-template
Spaces. Once linked, the **Home** tab (`?tab=home`) appears before Board while Board stays
the default route. Inside Home, toolbar actions refresh the Space, toggle comments, open
`/space/:id`, switch the linked Space, or remove it; if the Space is deleted or unshared,
Home shows a recovery notice with **Choose another space** and **Remove Home space** actions.
Removal asks for confirmation first and doesn’t delete the Space. Cancel leaves Home as is;
the prompt closes if the Home space changes meanwhile. Removal checks that Home is
still the one shown; if it changed, it stays linked and the current Home appears instead.
While no Home space is linked and the Lead has recorded a suggested Home Space
(`home_space_suggestion_id`) that the owner hasn't hidden, the project owner sees it above the
board lanes when Spaces and the Factory beta are on, once neither the mandate notice nor the team
setup prompt shows and the roster shows setup done with none queued or sent from this page, if
the Space still exists, is theirs and isn't a template.
It is highlighted like the mandate notice and offers **Set as Home** (sends `require_no_home_space`, so it links only if Home is still empty;
servers from before this check refuse it and nothing is linked) and, when the picker has another
non-template Space, **Choose another**, which opens the same picker. **✕** saves
`home_space_suggestion_dismissed` on the project, which can't be cleared, so no later suggestion
shows; the ⋯ menu still links one. The board reads the suggested Space, and once the notice shows, the picker's own Space list; it
hides the notice once the Space read finds it gone; older servers send no suggestion.
Actions the linked Space requests from Home go to the project's router session (the Lead unless the owner chose another role), including when the project has Editor or Manager shares, when that session is the viewer's own and has no direct editor or commenter grants. Delivery registers that session as the viewer's space session, replacing its earlier registration. Later actions from the Space's other surfaces use that registration while the session remains eligible; removing the Home link or turning Factory off does not itself remove the registration.
**Reply** on a selection in the Home Space stays on Home: the Space's session composer opens by the
selection with the quote in its draft, and sending, Escape, a click elsewhere or its close button
closes it. That draft is the one the session's chat panel on the board keeps, not the session
page's; a message the session still holds unsent comes back into it before the quote. A send that
fails after it closed opens it again: a failed upload says **Open session to retry** (its Retry
and Remove are in the session), and a failed text send says the message is back in the draft. A Space with no session opens New session with the quote, as from the Space's own page,
and **Ask in side chat** opens the session.
Inside Home, the Space may read this project's tickets (stage counts and a page of tickets) through
its `tickets.read` capability; the host reads them as the viewer, shares identical reads for about
5 seconds, and refuses a call that names no project when the Space is opened outside Home. Any Space with
`tickets.read` can also read another project by its ID (`client.tickets.forProject`), once the viewer allows
that project: each named project is asked about separately, a page load asks about at most five, and a
project the viewer cannot see is refused as a declined prompt is. A Space whose side panel is closed is off screen:
its ticket calls fail as unavailable, with no lookup and no prompt, until the panel opens again. Before a space's first ticket
read of a project, the viewer is asked: Allow is remembered in this browser for that space and project, across new
versions of a space the viewer owns and for the current version of anyone else's (Space details lists **Ask again** to forget it), Don't allow lasts for the
page load, and Not now (closing the prompt) refuses that call and asks again on the next one. While the Home tab is hidden, the Space's ticket calls fail as unavailable and read nothing.

When Spaces are on, including when the project has Editor or Manager shares,
the Lead offers a "<project name> overview" Space for the Home tab. It builds the
Space when none is linked, declares `tickets.read` only on an unshared project if the page needs ticket data, publishes
it, and links it itself with `home_space_set`, then tells the owner in one sentence that the
overview is on the Home tab. The tool is the Lead's own session only (whichever role routes
events), for the project's owner: the Space must be the owner's, published and not a template,
and it can't unlink. The tool needs a turn the owner opened; otherwise the Lead records the
Space with `home_space_suggest` (same Space checks, no owner turn needed; refused once Home is
linked or the owner hid the suggestion) and tells the owner the board offers it. If that refuses
too, the Lead points the owner to **⋯ → Home space**. Linking a Home space clears the suggestion. Once
`home_space_id` is set, the Lead keeps that Space current with new revisions and replaces it
with another of the owner's Spaces only when the owner asks or it rebuilds the page as a new
Space; it never deletes it. An open board without a Home space re-reads the project's settings on
its existing 30 s clock (owners with Spaces on only), so the Home tab appears within about 30
seconds without a reload. An owner's displayed board also keeps a settings connection to its
project's updates route (`changes: ["settings"]`, on a watch that carries no tickets) while the
board is visible, when the server advertises `factory_project_settings_changes`. The server admits
that opt-in only for the project's live owner: Factory must be on for the viewer in memory before
any project read. A socket is either a ticket socket or a settings socket. Settings are admitted
only on a socket with no ticket watches; an admitted settings subscription ignores ticket
interests until a settings-only watch with `changes: []` unsubscribes it. Ownership is always
enforced. One process-level settings listener, registered at app setup, dispatches each committed
settings write (settings, stage edits, identity retirement) on the event loop to that project's
admitted sockets only, in bounded batches per callback. The connection sends `settings_changed` to
them, and the board re-reads on it and again when the connection reopens. Cleanup disables the
project, so its subscriptions end with 4020 instead of receiving a frame. Writes made on another
server are not pushed. The 30 s clock picks them up only while no Home space is linked; otherwise
they show on the board's next settings read, such as a reopen or reload. A refused or ended
subscription closes with the application code 4020, and the web settings socket stays stopped on
it until its watchers or project change. Factory turned off for the deployment or the owner ends a
subscription at its heartbeat, or when a pending hint is dispatched, with the same code. A failed
ownership check closes with 1011, and the reconnect re-reads settings when it reopens. The
subscription itself runs no periodic settings poll. Other viewers never opt in. Ticket writes
don't push a project-level frame yet. Shared projects receive the same Home guidance. Current, uncapped roles can read and maintain only the linked Home through the shared-project exception; owner-wide Space listing and non-Home reads, records, publishing and deletion remain owner-private. Before linking, only the current Lead can create a new Home candidate, show it beside its own session, upload revisions and publish it once. The server records the candidate's project and creating session; publication closes this build exception until the Lead links the Space as Home. Other roles cannot create or build unlinked candidates. Revisions that roles write through the shared-project exception cannot declare `sessions.read` or `tickets.read`.

The Lead builds a Home page unique to the project's mandate, not another Board view. It writes the page's own Space records and keeps both the page and its data current as the project progresses. When there is no data yet, the page uses the space skill's illustrated empty-state pattern to explain Home and what will appear. The SDK exposes `client.ui.visible` and `client.ui.onVisibilityChange` so pages can respond when shown or hidden; older hosts may not provide them. Tests: `tests/factory/test_role_guidance.py`, `tests/spaces/test_space_skill.py`, and `web/src/spaces/sdk/omnigentSdkRuntimeSource.test.ts`.

## Driving it with the repro environment

Preconditions: A Factory-enabled server, beta availability and a project shared
with a Viewer and Manager.

Ask the Lead to change kinds or approvals; a change that needs the owner shows its
proposal card in the Lead's chat for the owner to accept.

For `session_prompt_answer`, open a prompt in a role or child session, read its
generation as the project's router, and accept, decline or cancel it. Follow the
project's router instructions for owner approval; the tool does not enforce consent.
Check that the role receives the verdict, the reply reports delivery, and the
session records router attribution. A non-router caller must fail without delivery.
The route and transport journeys are in `tests/server/test_factory_session_prompts.py`.

Open `?tab=rules` as each caller. Check their readable sections and permitted Edit
links. Load another roles page, open Edit mandate as Manager, save in its dedicated
Mandate dialog without losing a ticket's unsent comment. Check browser Back between
Config sections. Open an old `?tab=rules&rules_section=tools` bookmark and check
that Advanced is selected. `FactoryTicketBoard.test.tsx` covers navigation and a
permission, older-server and refusal journey through the HTTP boundary.
`FactoryProjectRules.test.tsx` covers legacy links, query preservation and Copy
URL feedback; `shareLink.test.ts` covers deployment and embedded routing.

## Gotchas

Configured landing profiles do not resolve a particular ticket's current sign-off
policy. Missing fields are not empty policy. Board readers are owner-only and
shares exclude the owner. The optional owner-only Home Space tab (`?tab=home`,
configured from the owner's ⋯ menu **Home space** dialog when both `factory` and
`spaces` are enabled) sits beside Board and Config and clears `tab=home`
when searching tickets; the global shell, the right rail, a new editor,
and ownership transfer remain outside Config.

### Project templates

To start a new project from an export, open **New session → Build your Agent
Factory → Import YAML file** when the starter ideas and template flag are on.
Review the changes and instructions. **Cancel** discards the preview.
**Continue with YAML** opens the composer. Check the name, folder, runtime
and brief before choosing **Create project from YAML**. A server without
this creation route refuses the request. It never falls back to a blank project.

With Factory and `factory_config_templates` enabled, the project owner can
open **Config → Advanced → Export template** to download
`factory-template.yaml` (version 1). Review the file for private text before sharing.
Secret scanning can
catch recognizable credentials but cannot identify all sensitive prose.

In another Factory project you own, choose **Import template** and select the
file (UTF-8 `.yaml` or `.yml`, up to 512 KiB). Use a single YAML document
with unique keys, without tags, anchors, aliases or merge keys. Quote text
like `"yes"`, `"00123"` or `"null"`. Use `|` for multiline instructions.
Review the proposed changes and instructions.
Agents will follow the imported guidance. **Cancel** discards the preview.
**Confirm import** applies all changes together after checking the preview
against the destination again. If the setup changed, reopen the file to
preview it again.

- The mandate and Lead charter fill empty fields. A different existing value
  blocks import. Empty incoming text leaves existing guidance alone.
- Active roles and ticket kinds match by name. Identical definitions are
  reused. New ones receive local IDs. Different definitions and retired role
  name collisions block import. Adding kinds is blocked when an approval
  depends on **No kind**.
- A different workflow can replace only the default stages of an empty
  board without saved stage choices or approvals. Stage order, instructions,
  appearance and end outcomes travel together.
- Access, credentials, approval rules and decisions, routing, role bindings,
  agent and host settings, sessions and tickets stay with each project.
  Check **Agent teams → Routing** and **Approvals** before starting work.

Existing projects require no migration. The flag defaults to off. Older
servers omit it and older clients ignore it. If a request reaches a server
without support, retry the preview on a supported server. Unknown template
versions and fields are refused. Reimporting the same setup adds no duplicates.
