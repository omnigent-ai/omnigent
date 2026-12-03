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
have no relay and can't use it. Managed MCP servers can also return
display-only surfaces, labeled with the server's name; the `mcp-surface-*`
sub-features cover them.

## Sub-features

- `a2ui-render`: a `sys_a2ui_render` call validates the batch (catalog components, each component's keys and props as strictly as the web renderer's zod schemas, with the host Icon, no single-`@` keys but `@path` and `@call` below a component's root outside `@metadata`, no duplicate ids or empty `components`, child references without cycles or nesting past 24 levels, no `openUrl`) and records one mutation item per surface it touches, revision 1 for the creating item. A rejected batch comes back to the agent as a tool error with a code (`VALIDATION_FAILED`, `LIMIT_EXCEEDED`, `WAIT_UNREACHABLE`, `WAIT_UNSUPPORTED`) and a JSON Pointer to the offending message or component; nothing renders.
- `a2ui-update`: later calls with `updateComponents` or `updateDataModel` add items with the next revision on the same instance; a status card keeps updating in place.
- `a2ui-delete`: `sys_a2ui_delete` appends a `closed` item with no messages. The surface stays in the transcript, read-only, and its `surfaceId` can be created again as a new instance.
- `a2ui-retry`: a call's `op_id` is sha256 of its invocation and tool call ids. A retried call with the same `op_id` and the same messages returns its original result and adds no items; one that reuses the id with different messages is refused ("op_id reused with different messages").
- `a2ui-open-surfaces`: the session snapshot lists the live surfaces (`open_surfaces`), so a client that reconnects knows which ones are still interactive; a surface's full history is readable through the session's A2UI mutations route.
- `a2ui-limits`: per call 500 components, 64 KB and 1000 function calls, nested at most 8 deep, and no more null holes in a surface's arrays (from writing past an array's end) than its 12 KB data model could store; per component 2000 ids in a `children` or `tabs` list and a List template path of 1024 characters; per surface a stored state (its components and data model) of 16 KB compressed, checked before anything is written, plus 200 changes, a 12 KB data model, 1 MB of changes in total and 2000 drawn components (a List template's child counted once per row, a shared child once per reference); per session 20 open surfaces and 60 changes a minute. Past a per-surface limit the agent is told to recreate the surface.
- `a2ui-terminal`: the terminal REPL shows one line where a surface was created, `[A2UI surface: <title> — open in web]`.
- `a2ui-skill`: agents with the tool group get the agent-facing `a2ui` skill, with the component reference and examples.
- `mcp-surface-render`: a managed MCP tool whose result includes an embedded resource with MIME type `application/a2ui+json` shows that surface in the transcript, labeled with the server's name. The resource text is a JSON array of A2UI messages that creates and fills exactly one surface (`createSurface` plus `updateComponents`, optionally `updateDataModel`) with Omnigent's catalog. The model sees `[A2UI surface: <title>]` in its place; the title is the surface's `metadata.extensions.omnigent_title` on one line, else its namespaced id, such as `mcp:weather:main`. It is the same title the transcript shows.
- `mcp-surface-display-only`: MCP surfaces are read-only. Their buttons and inputs are inert, and the server rejects actions on them.
- `mcp-surface-ids`: each server's surface ids are namespaced as `mcp:<server>:<id>`. Two servers that both use `main` show two independent surfaces, and neither collides with an agent's own surfaces. A server name with characters an id can't hold, such as a space, `/` or `:`, has them replaced by `_` and gains a short hash of the name (`my weather` becomes `mcp:my_weather-19863e:main`), so names that differ only in those characters stay apart. A name that already ends like that hash, a `-` and six hex digits, gains one too, so it can't match another server's normalized name. The label keeps the server's real name.
- `mcp-surface-rerun`: calling the tool again replaces its surface. The earlier one closes and stays visible read-only, and the new one renders. A new surface the server refuses closes nothing, so the earlier one stays open. A retried delivery of the same call does not replace the surface it already rendered.
- `mcp-surface-cap`: MCP surfaces hold at most 8 of a session's 20 open slots, so agents always keep the rest, even when MCP calls run in parallel. A new one past that closes the oldest MCP surface, whichever server it came from, which then stays visible read-only; it closes nothing if the new one is refused. A call never closes a surface it rendered itself: once its own fill the 8, its next gets `[A2UI surface rejected: LIMIT_EXCEEDED]`.
- `mcp-surface-budget`: MCP surfaces use at most half of a session's 60 changes a minute, so the agent always keeps the rest. Replacing a surface costs two changes, and making room one more. Past that, the model sees `[A2UI surface rejected: LIMIT_EXCEEDED]`; a retried delivery of a call that already rendered still succeeds.
- `mcp-surface-rejected`: a resource that is not a valid self-contained surface renders nothing, and the model sees `[A2UI surface rejected: <code>]`, for example `VALIDATION_FAILED` or `LIMIT_EXCEEDED`. Causes include invalid JSON, more than one surface, no `updateComponents`, an update for another surface, another catalog, an unknown component, or a size limit. A result's resources are also measured before any is parsed: a ninth or later resource, a text over 64 KB, or texts that together pass 128 KB get `LIMIT_EXCEEDED`.
- `mcp-surface-suppressed`: nothing renders in any of these cases:
  - the result is an error, and the model sees the error text;
  - a TOOL_RESULT policy denies the result, asks about it, or rewrites it;
  - a TOOL_RESULT check of the surface's own JSON doesn't allow it unchanged (its label and state writes are ignored, not applied).

  Wherever the placeholder line is still in the output, the model sees `[A2UI surface rejected: POLICY_DENIED]` in its place.
- `mcp-surface-render-failure`: a surface the server refuses after policy, such as one over the session's open-surface limit, renders nothing, and the model sees the refusal's code in place of the placeholder, for example `[A2UI surface rejected: LIMIT_EXCEEDED]`. An unexpected server error reads `RENDER_FAILED`.
- `mcp-surface-off`: with the `a2ui` feature off, or on a server without surface storage, MCP results reach the model exactly as before.

## How to get to it (user POV)

- Turn it on: install `omnigent[a2ui]` on the server and on every runner host, start the server with `OMNIGENT_FEATURES=a2ui`, and give the agent `tool_groups: {a2ui: true}` (native sessions such as `omnigent claude` have it already).
- Ask the agent for a form or a choice ("ask me which region to deploy to with a picker"); the surface appears where the agent rendered it.
- Long-running work: ask for a status card it updates as it goes.
- Reload or reopen the session: surfaces rebuild from the stored items; live ones stay interactive, closed ones read-only.
- Terminal: `omnigent` REPL sessions show the one-line placeholder instead of the surface.
- MCP surfaces: in a session whose agent declares a managed MCP server (a `tools:` entry with `type: mcp`), ask for something that makes that server's tool return a surface. The surface appears at that point in the transcript.
- MCP surfaces across harnesses: SDK harnesses and native harnesses whose managed MCP calls go through Omnigent's MCP proxy behave the same.

## Driving it with the repro environment

Preconditions: the `omnigent-a2ui` package installed in the environment (the `test` dependency group includes it), and the server's `a2ui` feature on for any run that expects surfaces. The package's own tests run with `uv run --no-sync pytest integrations/a2ui -q`; they cover validation, the two-step write and retries, the registry, the routes and the runner tools. The MCP surface tests below need no running instance; they use in-process fakes and a temporary database.

- Core without the package (routes absent, no tools, no skill, empty `open_surfaces`, stored items still readable): `tests/test_a2ui_not_installed.py`.
- The item type parses and keeps nested `null` data-model values through the API shape: `tests/entities/test_a2ui_item.py::test_api_dict_round_trips_through_session_item`.
- The registry tables and the dropped `conversation_items` type check, upgrade, rerun and downgrade: `tests/db/test_migration_a2ui_surfaces.py::test_the_upgrade_changes_only_the_item_type_check` and `tests/db/test_migration_a2ui_surfaces.py::test_the_downgrade_refuses_while_a2ui_or_later_items_remain`.
- The terminal placeholder: `tests/repl/test_repl.py::test_render_history_item_shows_an_a2ui_surface_placeholder_once`.
- Human check with a live model: with the feature on and an agent with the tool group, ask for a one-field form and a status card it updates twice, then ask it to delete the form. Check the form appears once, the card shows each update, the deleted form stays visible and read-only, and a reload rebuilds both; then open the session in the terminal REPL and check its placeholder lines.
- Placeholder, prefixed ids, one surface per resource, and rejection lines: `integrations/a2ui/tests/test_a2ui_mcp_extraction.py::test_valid_part_becomes_placeholder_with_prefixed_surface_ids`, `::test_two_servers_with_the_same_surface_id_get_distinct_ids`, `::test_part_must_create_exactly_the_one_surface_it_updates`, `::test_part_failing_surface_validation_is_rejected_with_its_code` and `::test_resources_together_stay_within_twice_the_call_size`.
- Error results keep their error text and render nothing: `integrations/a2ui/tests/test_a2ui_mcp_extraction.py::test_error_result_drops_the_part_without_placeholder_or_note`.
- The runner hands surfaces over only when the server asks, and a retried call that asks differently is refused: `tests/runner/test_mcp_routes.py::test_a2ui_flag_returns_surfaces_beside_the_output`, `::test_without_the_a2ui_flag_surfaces_stay_in_the_result` and `::test_retained_operation_with_changed_params_is_a_conflict`.
- The runner validates a result's surfaces off its event loop, and only for results that hold one during a call that asks for surfaces: `tests/runner/test_mcp_routes.py::test_surface_validation_leaves_the_event_loop_free` and `integrations/a2ui/tests/test_a2ui_mcp_extraction.py::test_only_an_a2ui_resource_needs_extracting`.
- Display-only producers, policy suppression, re-run, replay and refused renders: `integrations/a2ui/tests/test_a2ui_mcp_render.py::test_allowed_parts_render_as_independent_display_only_surfaces`, `::test_policy_outcomes_other_than_unchanged_allow_render_nothing`, `::test_rerun_closes_the_live_surface_before_rendering_again`, `::test_replaying_the_same_operation_does_not_replace_its_surface`, `::test_a_part_the_service_rejects_is_logged_and_skipped` and `::test_a_part_from_a_server_that_did_not_serve_the_tool_is_refused`.
- The session cap and which surface it closes, and a refused part closing nothing: `integrations/a2ui/tests/test_a2ui_mcp_render.py::test_mcp_surfaces_past_the_session_cap_close_the_oldest_first`, `::test_mcp_surfaces_never_take_the_slots_agents_need`, `::test_a_call_whose_own_surfaces_fill_the_cap_renders_no_more`, `::test_a_call_keeps_its_own_surface_beside_older_ones_from_the_same_second` and `::test_a_refused_part_closes_no_surface_to_make_way`.
- MCP's share of the change limit: `integrations/a2ui/tests/test_a2ui_mcp_render.py::test_mcp_renders_leave_the_agent_half_the_minutes_changes` and `::test_a_replayed_mcp_render_is_not_refused_at_the_budget`.
- The feature gate through the MCP proxy: `integrations/a2ui/tests/test_a2ui_mcp_render.py::test_mcp_proxy_requests_and_renders_surfaces_only_when_enabled`.
- Human check of MCP surfaces with a live model:
  1. Turn on the `a2ui` server feature.
  2. Give a session a stdio MCP server whose tool returns a text block plus an `application/a2ui+json` resource that holds a Card with a Text and a Button.
  3. Ask the agent to call the tool. Confirm the card shows labeled with the server's name, the button does nothing, and the tool row's result reads `[A2UI surface: <title>]`.
  4. Ask for the call again. Confirm the first card turns read-only and a new one appears below it.
  5. Repeat with the resource's JSON broken. Confirm no card appears and the result reads `[A2UI surface rejected: VALIDATION_FAILED]`.

## Gotchas

- Two switches, both needed: the package (`omnigent[a2ui]`) and the server feature. Without either, the routes answer 404, `/v1/info` reports `a2ui` off, and runners drop the tools even for agents with `tool_groups.a2ui: true`.
- The package is needed on every runner host as well as the server. A runner without it registers no A2UI tools and does no MCP extraction, even while the server reports `a2ui` on.
- A surface missing from `open_surfaces` renders read-only. That covers surfaces copied into a fork or import (their registry rows aren't copied), surfaces of a closed instance, and every surface while the feature is off.
- A server with a split conversation database runs with A2UI off, logging why: migrations never touch that database, so a rollback couldn't remove its A2UI items.
- A change whose transcript write fails is undone at once when its item is confirmed absent and no other surface of the same call was saved, so the surface takes the next change right away. A change whose outcome can't be checked, because the transcript can't be read either or the server stopped mid-write, or one whose call already saved another surface, holds its surface: other changes to it are refused with "retry in a few minutes" until the original call is retried, which completes it, or the change expires after five minutes.
- Known limitation: a retry is recognized only among an instance's last 50 ops and for 60 seconds after it closes. A later retry of a call that created a surface creates it again.
- Known limitation: a writer rechecks that its change is still pending just before appending the item, and aborts with "expired; retry the call" if it was rolled back. A writer that stalls between that recheck and the append, or replays a call another replica is undoing, can still land an item for a rolled-back revision; clients draw it all the same, so the next write to that surface takes the item's change into the registry in place of its own and refuses with "landed first; retry the call". In a batch that touches several surfaces, an expiry after some of its items landed leaves those in place; a retry finishes those, then refuses with "only partly saved", naming the surfaces whose changes were lost. The same happens when a call's first transcript write fails after its item actually landed: that surface's change stays pending to be completed, but the call's other surfaces are released at once, so a retry finishes the first and names the others as not saved.
- The 16 KB stored-state cap is the limit agents hit first: about 30 KB of ordinary JSON text fits, less for content that compresses poorly, such as random ids.
- `wait=true` needs a Button with an event action reachable from `root` outside any List template; a server without action support answers `WAIT_UNSUPPORTED`.
- Only MCP servers declared in the agent spec and run by the runner can show surfaces. Connector-native MCP tools that run inside the Claude CLI, and registry-hosted MCP services, never do.
- A2UI's template form for MCP (a `_meta.ui.resourceUri` result carrying only a data update) is not supported. It gets the rejection line.
- The surface's transcript entry lands just before its tool call's result.
- Any embedded resource the runner doesn't lift out still fails to format, and the call errors. This applies to all such resources while the feature is off, and to other MIME types while it's on. For a before-and-after comparison with the feature off, use a tool that returns text only.

### Known limitations

- Two resources with the same `surfaceId` in one result: the second replaces the first.
- MCP calls in one session on two server replicas at once each choose what to close on their own, so the cap can be passed until the next MCP render closes the excess; the session's 20-surface limit still holds. Other calls' surfaces created within the same second close in no fixed order.
- Replacing or making room closes the old surface and renders the new one in two writes, after every check on the new one, including room for both in this minute's change limit, has passed. Another server replica writing to the same session between the two can take the last change or open slot, and the new render then fails with the old surface already closed. Two replacements of one surface at once can likewise end with one live surface and a spurious `VALIDATION_FAILED` line.
- The server renders a surface only when the runner names the server the agent's spec routes the called tool to, the longest configured name the tool starts with, and only under that server's `mcp:<server>:` ids; a part naming another server gets `[A2UI surface rejected: VALIDATION_FAILED]`. Beyond that it trusts the runner.
