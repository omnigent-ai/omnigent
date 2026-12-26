# Omnigent tools under Claude Code's managed-mcp.json

An organization can pin Claude Code's MCP servers with an enterprise
`managed-mcp.json` (`/Library/Application Support/ClaudeCode/managed-mcp.json` on
macOS, `/etc/claude-code/managed-mcp.json` on Linux). While that file exists, Claude
Code loads only the servers it lists. It ignores user, project and plugin servers, and
it refuses `--mcp-config`, which is how Omnigent normally hands each claude-sdk and
claude-native session its own tools (`sys_session_*`, `sys_os_*`, skills and the rest).

To keep those tools, add one static `omnigent` entry to the file. Omnigent sets the
variables it reads for each session, so the same entry serves every session and
every user on the machine.

## The entry

Merge this into the file's `mcpServers` and keep the organization's other servers:

```json
{
  "mcpServers": {
    "omnigent": {
      "command": "${OMNIGENT_MCP_RELAY_PYTHON}",
      "args": [
        "-I",
        "-m",
        "omnigent.harnesses.claude_native.bridge",
        "serve-mcp",
        "--bridge-dir",
        "${OMNIGENT_MCP_RELAY_BRIDGE_DIR}"
      ],
      "env": {
        "PYTHONUNBUFFERED": "1",
        "TMPDIR": "${OMNIGENT_MCP_RELAY_TMPDIR}",
        "OMNIGENT_HARNESS_TMP_PARENT": "${OMNIGENT_MCP_RELAY_SOCKET_DIR:-}"
      },
      "timeout": 87000000
    }
  }
}
```

- Name the entry `omnigent`. Sessions call these tools `mcp__omnigent__<tool>`, and
  Omnigent looks for this name to decide whether the entry is deployed.
- Keep the `${...}` references as written. Claude Code expands them from its own
  environment when it starts:

| Variable | Set by Omnigent to |
| --- | --- |
| `OMNIGENT_MCP_RELAY_PYTHON` | The Python interpreter that runs Omnigent. |
| `OMNIGENT_MCP_RELAY_BRIDGE_DIR` | The session's private relay directory, which also holds the relay's access token. |
| `OMNIGENT_MCP_RELAY_TMPDIR` | The temporary directory Omnigent's relay directories live under. |
| `OMNIGENT_MCP_RELAY_SOCKET_DIR` | Where the relay's control socket goes. claude-sdk sessions get a private directory, so a sandbox can grant it without sharing the socket root. claude-native sessions get the configured harness socket root (`OMNIGENT_HARNESS_TMP_PARENT`). Empty means the default root. |

An entry deployed before `OMNIGENT_HARNESS_TMP_PARENT` was added still works
for unsandboxed sessions. A claude-sdk session in a macOS Seatbelt sandbox
needs that line: without it, the relay can't create its control socket and
exits.

- If managed settings define `allowedMcpServers`, also list
  `{"serverName": "omnigent"}` there. Claude Code applies that allowlist to any
  managed entry that uses `${VAR}`, and drops the entry silently when it isn't listed.
- Don't name `omnigent` in `deniedMcpServers`. The denylist wins over the allowlist,
  and Claude Code drops a denied entry just as silently. Omnigent reads only
  `managed-mcp.json`, not this policy, so with the entry denied or left off the
  allowlist, sessions start without Omnigent's tools and without the missing-entry
  warning. claude-sdk tells the model that a missing `mcp__omnigent__` tool means the
  managed server didn't load, so it reports that instead of retrying.

> **Security note.** This entry hands its executable (`${OMNIGENT_MCP_RELAY_PYTHON}`)
> and its tool surface (the bridge directory) to whatever environment launches Claude
> Code. A Claude started separately can set these variables and run another program
> under the approved `omnigent` name. An organization that needs an
> administrator-fixed tool catalog shouldn't deploy this entry.

## What happens

- **With the entry:** claude-sdk sessions start with Omnigent's tools, and
  claude-native sessions get them back.
- **Without it:** sessions still start, but without Omnigent's tools. The runner
  logs a warning that points to this page.
- **Outside Omnigent:** a plain `claude` started by hand doesn't have these
  variables, so `claude mcp list` reports the `omnigent` entry as failed to connect.
  Nothing else is affected.
- **In a Linux bubblewrap sandbox:** each claude-sdk Claude Code process can read the
  managed config directory and use only its own session's relay directory. Other
  sessions' relay directories stay hidden.

`/mcp` in an Omnigent session lists only the servers in `managed-mcp.json` while the
file exists, because those are the only ones Claude Code loads. The `omnigent` entry
itself is never listed. To report sign-in state for the managed servers, see
[MCP_AUTH_STATUS.md](MCP_AUTH_STATUS.md).

## Tool call time limit

Through this entry, each Omnigent tool call runs in the relay with a budget of 300
seconds of active work. Time spent waiting for an approval doesn't count. When a
call runs past it, Omnigent asks the tool to stop and returns an error: "Omnigent
tool dispatch timed out after 300s of active work (approval waiting excluded).
Cancellation requested; completion is unknown." The work may have finished in
part, so check its effects before retrying. A `sys_os_shell` command given a
longer `timeout` of its own gets that timeout plus 15 seconds instead, up to 7215
seconds, and the error names that budget. Other tools keep the 300-second budget.
Claude Code's own limit on an MCP tool call also applies. The entry's `timeout`
sets it to a day and 10 minutes, a little over how long an approval waits for an
answer, in place of `MCP_TOOL_TIMEOUT` for Omnigent's tools. Keep it: with a shorter
limit, Claude Code ends a call that is still waiting for an approval, such as a
`sys_scheduled_task_update`, as "timed out", and Omnigent cancels it, so its change
isn't made.

Native sessions use the same relay budget. There, an MCP server's own `timeout`
in the agent spec also raises it for that server's tools, up to the same limit.

Without a managed file, claude-sdk runs Omnigent's tools in-process, where this
relay budget doesn't apply.
