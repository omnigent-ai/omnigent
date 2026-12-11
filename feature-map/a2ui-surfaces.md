# A2UI surfaces

An A2UI surface is a small interactive UI (a form, a choice picker, a status
card) that an agent draws inline in the session transcript with the
`sys_a2ui_render` tool, using A2UI v1.0 messages and the catalog
`urn:omnigent:a2ui:catalog:basic-subset:v1`. Omnigent draws it with its own
components, not an iframe. Each accepted change is stored as an
`a2ui_surface_mutation` transcript item, and clients rebuild the surface from
those items. `sys_a2ui_delete` closes a surface, which stays visible and
read-only. A2UI is optional twice over: the `omnigent-a2ui` package must be
installed (`omnigent[a2ui]`) and the server's `a2ui` feature turned on, and an
agent opts in with `tool_groups.a2ui: true`. Native harnesses that reach the
tool relay (Claude, Codex, Pi, OpenCode, Cursor, Kiro, Devin, Antigravity, Qwen,
Hermes) have it on unless they set `tool_groups.a2ui: false`; Goose and Kimi
have no relay and can't use it.

## Sub-features

- `a2ui-render`: a `sys_a2ui_render` call validates the batch (catalog components, each component's keys and props as strictly as the web renderer's zod schemas, with the host Icon, no single-`@` keys but `@path` and `@call` below a component's root outside `@metadata`, no duplicate ids or empty `components`, child references without cycles or nesting past 24 levels, no `openUrl`) and records one mutation item per surface it touches, revision 1 for the creating item. A rejected batch comes back to the agent as a tool error with a code (`VALIDATION_FAILED`, `LIMIT_EXCEEDED`, `WAIT_UNREACHABLE`, `WAIT_UNSUPPORTED`) and a JSON Pointer to the offending message or component; nothing renders.
- `a2ui-update`: later calls with `updateComponents` or `updateDataModel` add items with the next revision on the same instance; a status card keeps updating in place.
- `a2ui-delete`: `sys_a2ui_delete` appends a `closed` item with no messages. The surface stays in the transcript, read-only, and its `surfaceId` can be created again as a new instance.
- `a2ui-retry`: a call's `op_id` is sha256 of its invocation and tool call ids. A retried call with the same `op_id` and the same messages returns its original result and adds no items; one that reuses the id with different messages is refused ("op_id reused with different messages").
- `a2ui-open-surfaces`: the session snapshot lists the live surfaces (`open_surfaces`), so a client that reconnects knows which ones are still interactive; a surface's full history is readable through the session's A2UI mutations route.
- `a2ui-limits`: per call 500 components, 64 KB and 1000 function calls, nested at most 8 deep, and no more null holes in a surface's arrays (from writing past an array's end) than its 12 KB data model could store; per component 2000 ids in a `children` or `tabs` list and a List template path of 1024 characters; per surface a stored state (its components and data model) of 16 KB compressed, checked before anything is written, plus 200 changes, a 12 KB data model, 1 MB of changes in total and 2000 drawn components (a List template's child counted once per row, a shared child once per reference); per session 20 open surfaces and 60 changes a minute. Past a per-surface limit the agent is told to recreate the surface.
- `a2ui-terminal`: the terminal REPL shows one line where a surface was created, `[A2UI surface: <title> — open in web]`.
- `a2ui-skill`: agents with the tool group get the agent-facing `a2ui` skill, with the component reference and examples.

## How to get to it (user POV)

- Turn it on: install `omnigent[a2ui]` on the server and on every runner host, start the server with `OMNIGENT_FEATURES=a2ui`, and give the agent `tool_groups: {a2ui: true}` (native sessions such as `omnigent claude` have it already).
- Ask the agent for a form or a choice ("ask me which region to deploy to with a picker"); the surface appears where the agent rendered it.
- Long-running work: ask for a status card it updates as it goes.
- Reload or reopen the session: surfaces rebuild from the stored items; live ones stay interactive, closed ones read-only.
- Terminal: `omnigent` REPL sessions show the one-line placeholder instead of the surface.

## Driving it with the repro environment

Preconditions: the `omnigent-a2ui` package installed in the environment (the `test` dependency group includes it), and the server's `a2ui` feature on for any run that expects surfaces. The package's own tests run with `uv run --no-sync pytest integrations/a2ui -q`; they cover validation, the two-step write and retries, the registry, the routes and the runner tools.

- Core without the package (routes absent, no tools, no skill, empty `open_surfaces`, stored items still readable): `tests/test_a2ui_not_installed.py`.
- The item type parses and keeps nested `null` data-model values through the API shape: `tests/entities/test_a2ui_item.py::test_api_dict_round_trips_through_session_item`.
- The registry tables and the dropped `conversation_items` type check, upgrade, rerun and downgrade: `tests/db/test_migration_a2ui_surfaces.py::test_the_upgrade_changes_only_the_item_type_check` and `tests/db/test_migration_a2ui_surfaces.py::test_the_downgrade_refuses_while_a2ui_or_later_items_remain`.
- The terminal placeholder: `tests/repl/test_repl.py::test_render_history_item_shows_an_a2ui_surface_placeholder_once`.
- Human check with a live model: with the feature on and an agent with the tool group, ask for a one-field form and a status card it updates twice, then ask it to delete the form. Check the form appears once, the card shows each update, the deleted form stays visible and read-only, and a reload rebuilds both; then open the session in the terminal REPL and check its placeholder lines.

## Gotchas

- Two switches, both needed: the package (`omnigent[a2ui]`) and the server feature. Without either, the routes answer 404, `/v1/info` reports `a2ui` off, and runners drop the tools even for agents with `tool_groups.a2ui: true`.
- The package is needed on every runner host as well as the server. A runner without it registers no A2UI tools and does no MCP extraction, even while the server reports `a2ui` on.
- A surface missing from `open_surfaces` renders read-only. That covers surfaces copied into a fork or import (their registry rows aren't copied), surfaces of a closed instance, and every surface while the feature is off.
- A server with a split conversation database runs with A2UI off, logging why: migrations never touch that database, so a rollback couldn't remove its A2UI items.
- A change whose transcript write fails is undone at once when its item is confirmed absent and no other surface of the same call was saved, so the surface takes the next change right away. A change whose outcome can't be checked, because the transcript can't be read either or the server stopped mid-write, or one whose call already saved another surface, holds its surface: other changes to it are refused with "retry in a few minutes" until the original call is retried, which completes it, or the change expires after five minutes.
- Known limitation: a retry is recognized only among an instance's last 50 ops and for 60 seconds after it closes. A later retry of a call that created a surface creates it again.
- Known limitation: a writer rechecks that its change is still pending just before appending the item, and aborts with "expired; retry the call" if it was rolled back. A writer that stalls between that recheck and the append, or replays a call another replica is undoing, can still land an item for a rolled-back revision; clients draw it all the same, so the next write to that surface takes the item's change into the registry in place of its own and refuses with "landed first; retry the call". In a batch that touches several surfaces, an expiry after some of its items landed leaves those in place; a retry finishes those, then refuses with "only partly saved", naming the surfaces whose changes were lost. The same happens when a call's first transcript write fails after its item actually landed: that surface's change stays pending to be completed, but the call's other surfaces are released at once, so a retry finishes the first and names the others as not saved.
- Known limitation: If a native session's terminal can't start, an A2UI action's message is recorded once beside the start-up error and the action is dropped; the agent never receives it.
- Known limitation: native harnesses don't cancel a `wait=true` tool call when the turn stops, so the abandoned call can take a click the agent never sees. The server closes the session's open waits once it hears the turn stopped (a Stop in the web UI, Codex's own interrupt notice, or Claude's finished-turn hook), and later clicks arrive as messages. A Codex child thread or side chat calls through the relay of the session running it, so stopping one also closes that session's waits: one its main thread holds then ends early, and its click arrives as a message. On Codex, Cursor, Qwen and Kiro, whose transcripts never record the tool output, the runner acknowledges an action as delivered as it returns it, so a click in the moment before the server hears of the interrupt is lost, and so is a result the CLI drops after receiving it; an interrupt or failure before the call returns takes the acknowledgement back. Cursor, Qwen and Kiro set their own MCP tool timeouts: one that ends the call early cancels it through the relay, and the click arrives as a message. Other harnesses don't acknowledge: a click an abandoned call took, for example after an interrupt in Claude's own terminal, which the server never hears of, comes a minute later as a message that may duplicate the tool result.
- The 16 KB stored-state cap is the limit agents hit first: about 30 KB of ordinary JSON text fits, less for content that compresses poorly, such as random ids.
- `wait=true` needs a Button with an event action reachable from `root` outside any List template; a server without action support answers `WAIT_UNSUPPORTED`.
