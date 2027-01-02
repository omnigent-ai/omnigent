# Host process extensions

A trusted, installed Python package can add host-local background work. This
interface is separate from the server and browser extension catalog.

Register a no-argument `HostExtension` implementation in the
`omnigent.host_extension` entry-point group:

```toml
[project.entry-points."omnigent.host_extension"]
example = "example_host.extension:ExampleHostExtension"
```

Select it before starting the host, including when the CLI starts a host daemon:

```bash
OMNIGENT_HOST_EXTENSION=example omni host
```

The selector must match exactly one installed entry point. Without it, the host
does not load an extension. Entry-point discovery, import, and construction run
synchronously before the host event loop; keep imports and constructors light.

`HostExtension` defines async `start()` and `stop()` callbacks and an
`owned_pids` property. Return the PIDs of direct children whose exit status
the extension will collect. The host excludes those PIDs from its orphan reaper.

The optional synchronous `attach()` callback receives a read-only
`HostExtensionContext` once, on the host's event-loop thread, just before
`start()`. The context holds the `host_id`, the `server_url` the host connects
to, and `live_session_ids()`, which returns the IDs of the sessions whose
runner hasn't exited. It never blocks. Call `live_session_ids()` only on the
event-loop thread, for example from `start()` or a task that `start()` creates;
on any other thread, including in `before_runner_spawn()`, it raises
`RuntimeError`. If `attach()` raises, the host logs it and treats it as a
failed start: `start()` doesn't run, and `stop()` does. An extension that
doesn't need the context can leave `attach()` out.

The optional synchronous `before_runner_spawn()` callback receives the
server-provided session ID and canonical harness (if present), the validated
workspace, token-bound runner ID, and server URL.
It runs on the runner-spawn worker thread immediately before the runner starts.
Keep it short and local; exceptions are logged and the runner still starts.
It can run while a `start()` that overran its budget is still finishing, or
while `stop()` cleans up after a failed start, and it runs alongside the
event-loop callbacks and `owned_pids` reads. Make it tolerate partial
initialization and guard any state it shares with them.

The host allows one second for `start()` before connecting and five seconds for
`stop()` during graceful in-process shutdown. It logs and cancels callbacks
that exceed those budgets. Callbacks must keep the event loop responsive and
honor cancellation at await points; an async timeout cannot interrupt blocking
synchronous work. A failed start schedules cleanup without delaying connection.

`stop()` also runs after a failed start. SIGTERM, including the signal sent by
`omni host stop`, terminates the process without invoking `stop()`. Design child
processes and OS resources to handle that exit path.
