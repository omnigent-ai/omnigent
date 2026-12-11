# Terminal lifecycle diagnostics

Structured fields distinguish terminal disappearance from session failure.
Error severity, terminal lifecycle behavior, and dashboard exclusions are
unchanged. Deploy the updated runner before expecting these fields.

The debug-log sink stores `event_name` separately and serializes non-null
`attributes` values as strings. Booleans appear as `True` or `False`.

## Events and correlation

- `terminal_probe_failed`: the existing capture-pane warning.
- `terminal_unavailable`: the existing three-probe error.
- `terminal_exit_observed`: an informational lifecycle record with the owning
  `session_id`, `terminal_lifecycle` (`required` or `auxiliary`),
  `session_status_before_exit` (`idle`, `running`, or `unknown`),
  `terminal_exit_status` when known, and `superseded`.
- `terminal_close_requested`: an informational record before the explicit
  terminal-close path runs. It does not assert who requested the close or that
  cleanup succeeded.

Join records by `attributes['terminal_instance_id']`. The identifier is unique
to a terminal instance, so a replacement with the same name/key is distinguishable.
Watcher logs may inherit a runner's primary session; the lifecycle record carries
the actual owning session, including subagents.

The probe error includes `consecutive_probe_failures`, `last_capture_age_ms`,
`pane_output_seen`, `keep_alive_after_exit`, and `shutdown_requested`.
An absent `terminal_exit_status` means unknown, not success. An auxiliary terminal
exit does not by itself prove an agent failure. A required terminal exiting while
idle differs from losing it during a turn. Check the subsequent turn-status
event for the actual user-visible outcome.

Lifecycle metadata excludes command arguments and filesystem paths. Codex
terminal-text excerpts can include either, along with other user content.
Pane text is limited to Codex `terminal_exit_observed` records: registered
terminals export `terminal_last_output`, a bounded excerpt of the final screen
with terminal control sequences stripped and known credential patterns redacted.
This existing excerpt is exported independently of
`OMNIGENT_HARNESS_STDERR_ENABLED`.

A terminal that exits before registration also emits `terminal_exit_observed`,
with `before_observation=True`. Available exit metadata is always included;
only Codex with the flag enabled includes a sanitized recent-output tail. Other
terminals' lifecycle-event attributes contain no pane text.

Exit handling can retain recent scrollback in memory before tmux cleanup, even
with the flag disabled. The flag gates the new diagnostic consumers' reads and
exports of this history, including Codex startup-error excerpts; it is not a
switch for all terminal text retention or existing logging. See
[Native harness diagnostics](harness-diagnostics.md) for the capture bounds,
startup-failure fields, and app-server logging controls.

## Idle-poll backoff

Native-terminal idle watchers slow their tmux polling after a pane stays
quiet, then return to the base cadence on a pane change, a new turn, or an
explicit wake. Idle and exit edges can therefore be reported up to one
backed-off interval late.

Set `OMNIGENT_TERMINAL_IDLE_POLL_BACKOFF=0` (or `false`/`no`/`off`) before
launching the host to pin the pre-backoff polling rate; any other value or
leaving it unset keeps backoff enabled. The host forwards it through the
daemon to spawned runners, where the watcher reads it, so set it once on the
host.

## Extended keys behind a multiplexer

Native terminals run in a private tmux that reads no user config. tmux asks the
attached terminal for extended keys, such as Shift+Enter, only when it detects
support, which it cannot do through another multiplexer or an SSH hop. There,
Shift+Enter reaches the pane as plain Enter.

Set `OMNIGENT_TMUX_TERMINAL_FEATURES` before launching the host to append a
tmux `terminal-features` entry, for example `xterm*:extkeys`. Leaving it unset
keeps support negotiated with the attached terminal. Like the backoff switch,
the host forwards it to spawned runners. New terminals pick it up; existing
ones keep their tmux options.

## Verification

```sh
uv run --no-sync pytest -q tests/inner/test_terminal.py tests/runner/test_resource_registry.py
```

Run `omnidev` and explicitly close a disposable terminal. Verify that
`terminal_close_requested` carries its session and terminal-instance identifiers
in the debug-log table. For a naturally observed terminal disappearance, use the
instance identifier to find the probe warning and lifecycle record. Compare
required/auxiliary and prior session status against the subsequent turn outcome.
