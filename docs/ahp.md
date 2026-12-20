# Omnigent sessions in VS Code (Agent Host Protocol)

VS Code can show agent sessions from a remote **agent host** in its chat view.
It talks to the host over the Agent Host Protocol (AHP), JSON-RPC over a
WebSocket. With the `ahp_host` feature on, the Omnigent server is such a host
at `WS /v1/ahp`: VS Code lists the user's sessions, opens one as a chat, sends
messages, streams the replies and tool calls, answers approval prompts and
stops a running turn.

The feature is off by default. Turn it on with:

```bash
OMNIGENT_FEATURES=ahp_host
```

It is read on each new connection, so turning it off refuses the next
connection without a restart. Connections already open stay open until they
close.

## What a client sees

- **Agents**: the registered agents the user can launch, one AHP provider each.
- **Sessions**: the user's own 100 most recently updated top-level sessions
  (not ones shared with them).
  Sub-agent sessions are left out. A session created elsewhere shows up the
  next time the client lists sessions; the host does not push it.
- **One chat per session**: its turns are the session's items, grouped by user
  message. Older turns load page by page as the client scrolls.
- **Live updates** for each chat the client has open (at most 25 per
  connection): streamed text and reasoning, tool calls and their results,
  approval prompts, status and title changes, and messages sent from other
  clients such as the web UI. Omnigent's `[System: ...]` notes show as system
  notices, e.g. "Model changed to haiku".
- **Actions**: send a message, queue one while a turn runs, stop a turn, and
  approve or deny an approval prompt. Creating a session picks the user's first
  launchable host. Deleting a session from the client is refused.
- **Status and usage**: what a running session is doing ("Running a tool",
  "Waiting for approval", "Thinking") and each turn's token usage.
- **Model picker**: the agent's default plus the models its harness can run on
  the user's host. Picking one sets the session's model override; the model
  picked for a new session's first message is applied without a note.
- **Archive and read state**: archiving in VS Code archives the session;
  marking it read or unread updates the same read state the web UI shows.
- **New sessions** are created in Omnigent when the first message is sent, so
  a draft the user abandons in VS Code leaves no empty session.
- **Folders**: sessions are grouped under their folder on the host. To start a
  session, pick a folder on that host in VS Code's folder picker; browsing
  starts in the host's home folder and only the host's owner can browse it.

Approval prompts show as tool calls waiting for confirmation. Approving one in
VS Code sends `accept`; denying it sends `decline`.

## Connecting VS Code

Add the host to the `chat.remoteAgentHosts` setting:

```jsonc
"chat.remoteAgentHosts": [
  { "address": "wss://omnigent.example.com/v1/ahp", "name": "Omnigent" }
]
```

VS Code opens the socket from its window, so the handshake carries the
window's `Origin` (`vscode-file://vscode-app` on desktop). Where the server
restricts WebSocket origins, add it:

```bash
OMNIGENT_WS_ALLOWED_ORIGINS=vscode-file://vscode-app
```

A local single-user server (`omnigent serve` on your own machine) always
restricts origins to loopback pages, so it needs this setting too. Use
`ws://127.0.0.1:<port>/v1/ahp` as the address.

## Sign-in

| Server auth mode | How AHP identifies the user |
| --- | --- |
| Auth off | No sign-in; everything runs as the server's single user. |
| Local single-user (`OMNIGENT_LOCAL_SINGLE_USER`) | The handshake identity, as for the rest of the API. |
| OIDC with Microsoft Entra ID and `OMNIGENT_AHP_ENTRA_RESOURCE` | VS Code signs in with its Microsoft account support and sends an Entra access token; see below. |
| Anything else (header/proxy auth, accounts, OIDC without the resource) | Not supported yet. The handshake is refused with a policy violation. |

In OIDC mode the host ignores cookies on the handshake, so a web page can't
open the socket as a signed-in user. Only a token sent with the protocol's
`authenticate` request counts. A client that hasn't signed in within 30
seconds of connecting is disconnected, and can sign in after it reconnects.

### Entra setup

The server must already use Entra for web sign-in (`OMNIGENT_OIDC_ISSUER`
pointing at the tenant's v2.0 issuer). Then, in the Entra app registration
that Omnigent uses (or a separate one for the API):

1. **Expose an API.** Set the Application ID URI, e.g.
   `api://11111111-2222-3333-4444-555555555555`, and add a delegated scope
   named `user_impersonation`.
2. **Authorize VS Code.** Under *Authorized client applications*, add VS
   Code's client id `aebc6443-996d-45c2-90f0-388ff96faa56` for that scope.
   Without it, each user (or an admin, once for the tenant) must consent.
3. **Configure the server:**

   ```bash
   OMNIGENT_AHP_ENTRA_RESOURCE=api://11111111-2222-3333-4444-555555555555
   ```

The host advertises that resource to VS Code, which asks the user to sign in
with Microsoft when they first open the host's sessions, and again before the
token expires. Optional settings:

| Variable | Default | Purpose |
| --- | --- | --- |
| `OMNIGENT_AHP_ENTRA_SCOPES` | `<resource>/user_impersonation` | Space-separated scopes VS Code requests. |
| `OMNIGENT_AHP_ENTRA_AUDIENCES` | The resource and `OMNIGENT_OIDC_CLIENT_ID` | Comma-separated accepted `aud` values (v1 and v2 tokens differ). |
| `OMNIGENT_AHP_ENTRA_ISSUERS` | `OMNIGENT_OIDC_ISSUER` | Comma-separated accepted `iss` values. Add `https://sts.windows.net/<tenant>/` to accept v1 tokens. |
| `OMNIGENT_AHP_ENTRA_USER_CLAIM` | `OMNIGENT_OIDC_EMAIL_CLAIM` | Claim holding the user's email, e.g. `preferred_username`. |

A token is accepted only when it is a delegated user token carrying one of the
scopes, signed by the tenant, for an accepted audience. Its user claim then
goes through the same checks as web sign-in:

- `email` must carry `email_verified`. Any other claim, such as Entra's
  `preferred_username`, needs `OMNIGENT_OIDC_SKIP_EMAIL_VERIFICATION`, which
  web sign-in with that claim already requires.
- The user must pass the admission rules (allowed domains, admin list,
  invites) at every sign-in, so removing a domain also locks out VS Code.
- The user must already have signed in to Omnigent in a browser. The AHP path
  never creates users.

When a token expires without VS Code sending a new one, the host stops the
connection's streams, refuses further requests and closes the socket; VS Code
reconnects and signs in again.

## Deployment notes

- **Calls back into the API.** Each connection reads and drives sessions
  through the public HTTP API as its user (in OIDC mode with a five-minute
  token the server mints for that user). By default it calls the address the
  socket arrived on, which is right for a single replica. On a deployment with
  several replicas, set `OMNIGENT_AHP_UPSTREAM_URL` to an internal URL that
  routes by session, so calls for a session on another replica reach it.
- **No server-side state.** Everything lives on the socket. A client that
  reconnects is asked to initialize again and gets fresh snapshots.
- **Idle timeouts.** VS Code sends `ping` requests while connected, which
  keeps load balancers with idle timeouts (for example a four-minute one)
  from closing the socket.
- **Cost.** Each open chat holds one session stream. Nothing runs for a
  client that is connected but has no chats open, and nothing runs at all
  while the feature is off.

## Limits

- Session lists don't update on their own; new sessions appear on the next
  list.
- One chat per session; VS Code's subagent and multi-chat views show nothing
  extra.
- Modes and other per-turn settings from VS Code are ignored; only the model
  choice is applied.
- Archived sessions are not listed, so a session archived from VS Code can be
  unarchived only in the web UI.
- File edits show as tool calls, not as VS Code's editable diffs.
- With Entra sign-in, VS Code asks where browsing starts before the user
  signs in, so the host can't name the home folder. The folder picker starts
  from an existing session's folder instead, and with no such session VS Code
  offers no picker.
- A session needs a folder; one started without a folder is refused.
