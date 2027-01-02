# Test primitives

Start with the nearest existing scenario and the [test placement guide](../README.md).
Reuse sufficient coverage unchanged; otherwise extend a compatible scenario before
adding another test body. These helpers remove repeated mechanics while callers
retain configuration, fault injection and behavioral assertions.

| Need | Primitive | Existing example |
| --- | --- | --- |
| Bundle bytes and upload with caller metadata/client | `bundle_files`, `post_session_bundle` in [session.py](session.py) | [Headless subagent](../e2e/test_codex_native_headless_subagent_e2e.py) |
| Send text through the session events API | `send_user_text` in [session.py](session.py), with caller-owned client/session | [Pi dialogs](../e2e/test_pi_extension_ui_round_trip.py), [native Codex](../e2e/test_host_codex_native_e2e.py) |
| Trusted fixture with Python tools, custom policies, or host paths | `operator_agent_store`, `post_operator_session` in [operator_agents.py](operator_agents.py) | [Image result policies](../integration/test_mcp_image_http_round_trip.py) |
| Browser-suite session for an explicit identity | `create_user_session` in [_multi_user_server.py](../e2e_ui/collaboration/_multi_user_server.py) | [Default-public sessions](../e2e_ui/collaboration/test_default_public_sessions.py) |
| Isolated local server | `isolated_local_server` in [live_server.py](live_server.py) | [Multi-user server](../e2e_ui/collaboration/_multi_user_server.py) |
| Server CPU per operation from `/proc` (process tree, net of idle), with budget asserts gated on `OMNIGENT_CPU_BUDGETS=1` | `measure_cpu`, `idle_cpu_rate`, `process_tree_cpu_s`, `server_pid`, `requires_cpu_budgets` in [cpu_budget.py](cpu_budget.py) | [Streaming GC CPU](../e2e/test_streaming_server_gc_cpu_e2e.py), [host startup scan CPU](../e2e/test_host_startup_scan_server_cpu_e2e.py) |
| Read the spans a real process exports over OTLP/HTTP, per trace; `exporter_env` points a server at it and `traced_request` returns one request's spans | `OtlpTraceCollector` in [otlp.py](otlp.py) | [Session open query cost](../e2e/test_session_open_pending_prompt_queries_e2e.py), [policy check query cost](../e2e/test_policy_evaluate_spawn_tree_queries_e2e.py), [caller trace](../e2e/omnigent/test_run_omnigent_joins_callers_trace.py) |
| Create sub-agent sessions under a parent over the sessions API | `create_sub_agent_sessions` in [session.py](session.py) | [Policy check query cost](../e2e/test_policy_evaluate_spawn_tree_queries_e2e.py) |
| Frame a Connect streaming request and read its end-of-stream error code, over raw HTTP | `connect_frame`, `end_of_stream_code` in [connect_stream.py](connect_stream.py) | [Undeclared methods](../host/test_workspace_methods_not_served.py), [direct socket](../host/test_workspace_pull_requests.py) |
| Trusted local HTTPS for a fake upstream | `enable_https` in [https_server.py](https_server.py) | [Native agy gateway](../e2e_ui/shells/test_antigravity_gateway_setup.py) |
| github.com attachment images for a child process, redirected to GitHub's user-asset bucket, through a recording HTTPS proxy | `github_attachments`, `attachment_url` in [github_attachments.py](github_attachments.py) | [PR description image](../e2e_ui/github/test_new_pull_request_page.py) |
| Isolated CA for egress relay tests | `prepare_isolated_egress_ca` in [egress_ca.py](egress_ca.py) | [Claude worker containment](../inner/test_claude_worker_containment.py) |
| Ephemeral EC P-256 mTLS PKI helpers | `generate_mtls_ca`, `issue_mtls_leaf`, `write_combined_pem`, `peer_common_name` in [egress_pki.py](egress_pki.py) | [mTLS & HTTP/2 unit tests](../inner/egress/test_mtls_and_http2.py), [egress sandbox E2E](../inner/sandbox/test_egress_e2e.py) |
| HTTP/2 CONNECT client and DNS stub for egress proxy tests | `h2_client_exchange`, `resolve_to_ips` in [egress_h2.py](egress_h2.py) | [mTLS & HTTP/2 unit tests](../inner/egress/test_mtls_and_http2.py), [egress proxy tests](../inner/egress/test_proxy.py) |
| Stop a child: SIGTERM, then SIGKILL after a timeout, then reap it | `terminate_process` in [live_server.py](live_server.py) | [Server/runner lifecycle](server_runner.py), [bridge MCP tools](../harnesses/claude_native/test_claude_native_bridge.py) |
| Isolate native bridge cleanup in-process or give bridge subprocesses a short private `TMPDIR` with automatic cleanup | `isolate_native_bridge_roots`, `isolated_subprocess_bridge_root` in [native_bridge.py](native_bridge.py) | [Session bridge cleanup](../runner/test_delete_session_bridge_cleanup.py), [bridge MCP tools](../harnesses/claude_native/test_claude_native_bridge.py) |
| Port held until its process binds it | `reserve_port` in [live_server.py](live_server.py) | [Resilience lab](../e2e/resilience/lab/lab.py) |
| A Factory-enabled project with coordinated file lifecycle, file store and local artifact store, and a pending upload | `file_lifecycle_project`, `register_file` in [factory_files.py](factory_files.py) | [File lifecycle](../factory/test_file_lifecycle.py), [cross-backend coordination](../stores/test_factory_file_coordination.py) |
| Fail any test in `tests/factory` or `tests/server` whose cold sealed Factory settings open on an event loop | `sealed_settings_open_audit` in [factory_key.py](factory_key.py), imported by those conftests | [Factory routes](../server/routes/test_factory_routes.py) |
| Answer the deployment's Factory team hook with a team, for every project or one, or raise, and count the projects it's asked about | `team_hook` in [factory_team.py](factory_team.py) | [Team host placement](../server/test_factory_team_host_placement.py), [identity routes](../server/routes/test_factory_identity_routes.py) |
| Record SQL from a shared database or explicit independent engines, e.g. to prove a gated-off path runs none | `recorded_statements` in [statements.py](statements.py) | [Factory route gate](../server/routes/test_factory_routes.py), [Factory tools and hooks](../server/test_factory_tools_and_hooks.py) |
| A real server with Factory and Spaces on, a Factory project whose Lead is live and whose Space is its Home space, and file-content and write-statement checks for a read | `home_space_app`, `home_project`, `share_project`, `share_session`, `files_by_content` in [home_space.py](home_space.py) | [Home space router](../factory/test_home_router.py), [Home lookup route](../server/routes/test_spaces_routes.py) |
| Record the files a block opens and the directories it scans (`os.scandir`, `os.listdir`) under a root, optionally binary reads only or relative paths | `record_file_access` in [file_access.py](file_access.py) | [Owner cache routes](../server/routes/test_spaces_owner_cache.py) |
| Count the bytes each file under a root returns to its readers (text reads as UTF-8), e.g. to show a poll reads only what was appended | `count_bytes_read` in [file_access.py](file_access.py) | [Sub-agent spawn scan](../harnesses/claude_native/forwarder/test_subagent_discovery.py), [transcript cost](../harnesses/claude_native/forwarder/test_usage.py) |
| Run a write just as a reader reaches a file's end, with that reader's handle still open, e.g. a rewrite racing a scan | `run_at_end_of_file` in [file_access.py](file_access.py) | [Sub-agent spawn scan](../harnesses/claude_native/forwarder/test_subagent_discovery.py), [transcript cost](../harnesses/claude_native/forwarder/test_usage.py) |
| A filesystem path with `/` separators, for fault predicates that name a path on every platform | `posix_path` in [file_access.py](file_access.py) | [Owner cache](../stores/test_space_cache.py), [write deadline](../stores/test_space_write_deadline.py) |
| Receive a TestClient WebSocket JSON frame before an absolute deadline | `receive_json_before` in [websocket.py](websocket.py) | [Session updates](../server/routes/test_session_updates_ws.py) |
| Run a request as a task on a TestClient's serving loop and cancel it while its work is held, as a disconnecting caller's request is | `cancel_request_task` in [asgi.py](asgi.py) | [Cancelled space revoke and publish](../server/routes/test_spaces_owner_cache.py) |
| Fake viewer socket for the Chrome browser bridge, and its frames | `FakeChromeBrowserViewer`, `decode_viewer_frame` in [chrome_browser.py](chrome_browser.py) | [Runner bridge](../runner/test_chrome_browser.py) |
| A fixed UTC day for per-user cost budgets that span several days | `freeze_utc_day` in [utc_clock.py](utc_clock.py) | [Daily beside period budget](../server/test_account_revocation.py), [budget approvals](../runtime/policies/test_user_daily_cost_routing.py) |
| Poll a condition until it holds, sync or async | `poll_until`, `poll_until_async` in [polling.py](polling.py) | [Approval card](../e2e_ui/approvals/test_approval_card.py), [start session](../e2e_ui/start_session/test_start_session.py) |
| Name where a suspended task is waiting, as `file:line:function` frames, for a timeout message | `format_await_chain` in [async_tasks.py](async_tasks.py) | [Subagent wake](../server/routes/test_subagent_block_wake.py), [ask-yaml elicitation](../server/integration/test_policy_ask_yaml_tools_e2e.py) |
| Wait on a runner `TerminalInstance` screen, failing with the last screen | `wait_for_terminal_screen` in [polling.py](polling.py) | [Real Claude hidden prompt](../e2e/test_claude_native_hidden_prompt_e2e.py), [billing notice](../e2e/test_claude_native_billing_notice_e2e.py) |
| Expand a `managed-mcp.json` entry's `${VAR}` / `${VAR:-default}` values as Claude Code does | `expand_entry_value` in [managed_mcp.py](managed_mcp.py) | [Managed relay entry](../inner/test_claude_sdk_executor.py), [native relay env](../harnesses/claude_native/test_claude_native.py) |
| JSON-RPC lines with a stdio subprocess, each read bounded by a deadline even mid-line (POSIX) | `write_json_line`, `read_json_line` in [stdio_jsonrpc.py](stdio_jsonrpc.py) | [Bridge MCP tools](../harnesses/claude_native/test_claude_native_bridge.py), [managed relay entry](../inner/test_claude_sdk_executor.py) |
| Wait on a pexpect child's rendered terminal screen, not raw PTY bytes | `TerminalScreen` in [terminal_screen.py](terminal_screen.py); attach right after spawning | [REPL Ctrl+R search](../e2e/omnigent/test_repl_ctrl_r_search.py) |
| Server and runner lifecycle with a parent-owned listening socket | `server_runner` in [server_runner.py](server_runner.py) | [Runner shutdown](../e2e/test_runner_shutdown_mcp_notify_hang_e2e.py) |
| Assert a real server keeps answering (REST GET or sessions-updates watch round trip) while a heavy operation runs, e.g. an event-loop regression; pair with a slow-database bootstrap fault | `ResponsivenessProbe`, `rest_probe`, `session_updates_probe`, `assert_responsive` in [loop_responsiveness.py](loop_responsiveness.py) | [Slow session delete](../e2e/test_session_delete_keeps_server_responsive_e2e.py) |
| Real host with isolated identity/home | `isolated_host` in [host.py](host.py) | [Host reconnect](../e2e/test_host_transient_404_restart.py) |
| Front door that answers chosen HTTP requests (by method, path, headers or body) with 429 and `Retry-After` for a window, or with another response such as a 500, piping tunnels through, e.g. a runner write under a rate limit | `RequestRateLimiter`, `DoorRequest`, `server_error_response` in [request_rate_limiter.py](request_rate_limiter.py) | [MCP question under a limit](../e2e/test_mcp_elicitation_rate_limited_e2e.py), [MCP question the server fails](../e2e/test_mcp_elicitation_unreachable_e2e.py) |
| Per-user page, sync or async | `user_page`, `async_user_page` in [browser.py](browser.py) | [Permissions](../e2e_ui/collaboration/test_permissions_modal.py), [async readiness](../e2e_ui/chat/test_credentialless_host_harness_readiness.py) |
| Runner-bound Claude SDK session on the browser suite's mock model | `create_claude_sdk_session` in [_claude_sdk_session.py](../e2e_ui/_claude_sdk_session.py), with caller-owned runner id and agent-name prefix | [Title instructions setting](../e2e_ui/sessions/test_session_title_instructions_setting.py), [terminated CLI recovery](../e2e_ui/chat/test_claude_sdk_terminated_cli_recovery.py) |
| Flagged QuickPick ⌘K palette: flag on, run a command | `enable_quick_pick_palette`, `run_palette_command` in [_quick_pick_palette.py](../e2e_ui/_quick_pick_palette.py), with caller-owned query and expected option | [QuickPick palette](../e2e_ui/sessions/test_quick_pick_palette.py), [automation commands](../e2e_ui/scheduled/test_quick_pick_automation_commands.py) |
| Native-wrapper session | `create_native_session` in [native_session.py](native_session.py) | [Native workspace](../e2e_ui/messages/test_native_codex_workspace_cwd.py) |
| Local Codex marketplace/plugin install | `install_codex_plugin` in [codex_plugins.py](codex_plugins.py), with caller-owned home/workspace and names | [Plugin catalog](../harnesses/codex_native/test_skill_discovery.py), [both composers](../e2e_ui/chat/test_codex_plugin_skills.py) |
| Claude transcript records around a compaction that kept a request and tool pair outside its summary | `retained_compaction_transcript`, `claude_record` in [claude_compaction.py](claude_compaction.py) | [Compaction snapshot](../harnesses/claude_native/test_claude_native_compaction_snapshot.py), [session import](../test_session_import.py) |
| Provider resolution without the developer's config, overlay or ambient credentials | `isolate_provider_resolution` in [providers.py](providers.py) | [Host model options](../host/test_connect.py) |
| Ignore inherited proxy variables in a test directory | `clear_proxy_env` in [proxy_env.py](proxy_env.py), from that directory's autouse fixture | [Host tests](../host/conftest.py) |
| Whether the mock LLM server answers `/stats` yet, for a readiness loop | `mock_llm_answers` in [mock_llm.py](mock_llm.py) | [Process e2e fixture](../e2e/conftest.py), [browser e2e fixture](../e2e_ui/conftest.py) |
| Tool names from captured mock-provider requests | `advertised_tool_names` in [mock_llm.py](mock_llm.py) | [MCP enablement](../e2e/test_mcp_disabled_servers.py), [sidecar allow-list](../e2e_ui/chat/test_sidecar_mcp_allowlist.py) |
| Launch activation, strict MCP user settings and Claude/Codex config layers for executor hooks | `launch_activation`, `write_mcp_inheritance`, `isolate_codex_system_layers`, `isolate_claude_settings` in [mcp_disabled_servers.py](mcp_disabled_servers.py) | [launch planning](../test_mcp_disabled_servers.py), [Codex launch](../inner/test_codex_executor.py) |
| A tool call's result text from captured mock-provider requests; `find_captured_tool_result` returns `None` before it exists | `captured_tool_result`, `find_captured_tool_result` in [mock_llm.py](mock_llm.py) | [Nested-agent permission mode](../e2e/test_nested_agent_permission_mode_e2e.py), [native unprompted tools](../e2e/test_codex_native_unprompted_tools_e2e.py) |
| Runner whose Claude Code and Codex read test-owned `/etc/claude-code` and `/etc/codex` (managed settings, Codex system layers) in a private namespace (Linux) | `system_config_runner_bootstrap` in [system_config.py](system_config.py), passed to `start_runner(bootstrap=...)` | [Native unprompted tools](../e2e/test_claude_native_unprompted_tools_e2e.py) |
| Hermetic stdio ACP agent process | `FAKE_ACP_AGENT_SCRIPT`, `FAKE_ACP_AGENT_REPLY` in [acp_agent.py](acp_agent.py) | [Files tab survives an ACP reply](../e2e_ui/files/test_files_tab_survives_acp_reply.py) |
| Codex home with rollouts, `history_base` lineage and thread store | `CodexRollout`, `write_codex_thread_store` in [codex_rollout.py](codex_rollout.py) | [Codex import history](../e2e/test_host_import_codex_history_e2e.py) |
| Instructions and cycles every thread of another process (e.g. a server) retires around a callable, via `perf_event_open`, with the reason when it can't count | `count_process`, `instruction_counting_unavailable` in [instruction_count.py](instruction_count.py) | [Host startup scan CPU](../e2e/test_host_startup_scan_server_cpu_e2e.py) |
| Real SQL conversation store that declines optional direct spawn-tree reads (full-row fallback) | `FullRowsStore` in [conversation_store.py](conversation_store.py) | [Usage paging](../runtime/policies/test_builder.py), [deleted usage cursor](../server/integration/test_sessions_deleted_cursor_truncation_e2e.py) |
| Record the background tasks the server starts through a conversation store | `record_background_tasks` in [conversation_store.py](conversation_store.py) | [Archive stop after a launch](../server/test_managed_sandbox_stop_on_archive.py) |
| Real conversation store whose reads need their request's state, which each task it starts keeps until the task ends, even if cancelled before its first step | `RequestScopedStore` in [conversation_store.py](conversation_store.py) | [Deferred elicitation clear](../server/test_terminal_resolved_elicitation.py), [work outliving its request](../server/routes/test_work_outliving_cancelled_request.py) |

## Session inputs stay explicit

For browser-suite tests with an existing server URL and caller-owned agent bundle:

```python
from tests.e2e_ui.collaboration._multi_user_server import create_user_session

session_id = create_user_session(
    base_url,
    headers={"X-Forwarded-Email": "owner@example.test"},
    metadata={"title": "Shared workspace"},
    bundle=bundle,
)
```

This convenience function requires success and returns the session ID. Its module
imports browser fixtures and Playwright; non-browser callers should use
`post_session_bundle` and explicitly check success. For a negative request or an
exact response assertion, also use `post_session_bundle` with
the caller's client instead. This relative URL requires an `httpx.Client` with
`base_url` set to the test server (otherwise pass an absolute URL):

```python
from tests._helpers.session import post_session_bundle

response = post_session_bundle(
    client.post, "/v1/sessions", bundle, metadata=metadata, headers=headers
)
assert response.status_code == 403
```

`bundle_files` archives caller-supplied member names/bytes. Use
`create_native_session(client, base_url, harness="codex", metadata=metadata)` for
the production native-wrapper spec; it returns a response dict with `session_id`.
Its supported harnesses and model restrictions are documented in the function;
`tool_groups={"files": True}` turns on an opt-in tool group in that spec.
Neither upload helper binds a runner or deletes the session. Bind explicitly with
`bind_session_runner` when needed: binding can start native terminals.

## Own processes, preserve their configuration

Given pytest's `tmp_path`, an existing `live_server` and an authenticated
`httpx.Client(base_url=live_server)` (also used by `wait_online`):

```python
from tests._helpers.host import isolated_host

with isolated_host(tmp_path / "host", live_server, env=host_env) as host:
    host.wait_online(client, timeout=45, poll_interval=0.1)
    response = client.get(f"/v1/hosts/{host.host_id}/plugins")
    assert response.status_code == 200
```

`isolated_host` owns home/config/data, unique identity, logs and process cleanup.
Use a fresh root. It accepts `host_id`, `name`, `command`, `cwd`, environment
overrides/removals and an optional readiness callback. Pass `config` to seed
provider or other non-identity settings before the daemon starts. Readiness is explicit:
call `wait_online` or provide the callback. Do not use its preseeded identity to
test identity generation or malformed configuration. Keep those setups local.
Set identity through `host_id` and `name`; `env` cannot override the helper-owned
config, identity or process-log keys.

For a standalone server, `with isolated_local_server(root, env=server_env) as
base_url:` owns startup/readiness/cleanup. It defaults to single-user header auth;
multi-user tests override that setting. Existing profile or compatibility tests
should retain `start_live_server` or their corresponding fixture.

For a server and runner, start the runner explicitly:

```python
from tests._helpers.server_runner import server_runner

with server_runner(tmp_path / "stack", server_env=server_env) as stack:
    stack.start_runner(env=runner_env)
    # Drive the scenario through stack.base_url and stack.runner_id.
```

Environment overrides accept `None` to remove inherited variables. Caller
provider settings, faults, command entry points and compatibility requirements
must survive migration. Do not start an extra stack when a nearby fixture already
provides the required one. Inspect function contracts before extending an API.

On POSIX, unpinned servers inherit a listening socket held by the parent through
startup. Restarts reserve the same port again without keeping a parent listener
open during server downtime. Pinned compatibility interpreters and Windows keep
their existing bind-by-port launch path.

## Own user contexts, borrow the browser

Given an existing browser and session URL:

```python
from tests._helpers.browser import user_page

with user_page(browser, headers={"X-Forwarded-Email": "viewer@example.test"}) as page:
    # Install any required WebSocket relay/fault routes before navigating.
    page.goto(session_url)
```

`async_user_page` provides the same ownership with `async with`. Both close the
context even when page creation or the scenario fails, and leave the caller's
browser open. Pass browser context options such as viewport, device profile or
recording directory explicitly. HTTP identity headers do not authenticate a
WebSocket automatically. Preserve transport setup and deliberate disconnect
timing; nested contexts can express a user leaving while another stays online.

## When a primitive does not fit

Name the missing capability before adding setup. Extend a primitive when multiple
actual consumers benefit; keep unique lifecycle behavior local. Keep input
matrices at the lowest layer that exposes the failure, with higher-level coverage
for distinct production boundaries. Real consumers often cover a helper already;
add direct helper tests only for meaningful contract gaps. Measure test/support
LOC including helper growth, and preserve original reproduction evidence when
selecting smaller permanent coverage.

Operator provisioning requires the local server fixture to expose its database
and artifact directory through `operator_agent_store`. It uses the same
registration function as `server --agent`, then creates a session by agent id.
Use it only for operator-authored fixtures; upload validation and authorization
scenarios must keep `post_session_bundle`. External servers are not enrolled.
