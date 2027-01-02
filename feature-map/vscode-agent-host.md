# VS Code agent host

The server can serve the Agent Host Protocol at `WS /v1/ahp`, so VS Code lists the user's Omnigent sessions in its chat view and drives them there: open a session as a chat, send messages, watch replies and tool calls stream in, answer approval prompts and stop a turn. It is off unless the server enables `ahp_host`; see the [operator guide](../docs/ahp.md).

## Sub-features

- `ahp-list`: the host lists the user's agents as providers and their own 100 most recent top-level sessions; sub-agent sessions and sessions shared with them are left out. Sessions created elsewhere appear on the next list.
- `ahp-open-chat`: opening a session shows its history as turns, one per user message, with older turns loaded page by page. A running session shows its last turn as in progress, and a waiting approval as a tool call awaiting confirmation.
- `ahp-send`: a message sent from the client starts a turn; the reply's text, reasoning and tool calls stream in, and the turn completes when the session goes idle, or ends with an error when it fails. A second message while a turn runs is refused; a queued one is sent and shows as a new turn when the session takes it.
- `ahp-approve`: approving or denying a pending approval in the client answers it as `accept` or `decline`; an approval answered elsewhere closes in the client.
- `ahp-stop`: stopping the running turn interrupts the session.
- `ahp-create`: creating a session from the client launches the chosen agent on the user's first launchable host and keeps the client's session address, so later connections list it under the same address.
- `ahp-sign-in`: on an OIDC server with Entra, the client signs in with a Microsoft access token for the configured API; tokens for users who never signed in on the web are refused, and the client is asked to sign in again before the token expires.
- `ahp-off`: with the feature off, or in an auth mode the host doesn't support, the handshake is refused before anything else runs.

## How to get to it (user POV)

- VS Code: add the server's `/v1/ahp` address to the `chat.remoteAgentHosts` setting; its sessions show in the chat view's session list under that host.
- Any AHP client: connect a WebSocket to `/v1/ahp` and send `initialize`.

## Driving it with the repro environment

Preconditions: a server started with `OMNIGENT_FEATURES=ahp_host`. A local single-user server also needs `OMNIGENT_WS_ALLOWED_ORIGINS=vscode-file://vscode-app` before VS Code desktop can connect.

- Happy path against a real server, runner and the mock LLM (list, open, send, stream, complete): `uv run --no-sync pytest tests/e2e/test_ahp_host_e2e.py`.
- Protocol translation (turn grouping, streaming, tool calls, approvals, errors, cancel): `uv run --no-sync pytest tests/ahp/test_translate.py`.
- Connection behavior over a fake backend (initialize, reconnect, subscribe, send, approve, cancel, create, sign-in gating): `uv run --no-sync pytest tests/ahp/test_connection.py`.
- The route's gate, auth modes and upstream address: `uv run --no-sync pytest tests/server/routes/test_ahp_route.py`.
- Entra token checks (signature, audience, issuer, scope, app-only tokens, unknown users): `uv run --no-sync pytest tests/server/test_ahp_entra.py`.
- Human check: connect VS Code to a local server, open a session, send a message and confirm the reply streams in; then trigger an approval and answer it from VS Code.

## Gotchas

- VS Code desktop sends `Origin: vscode-file://vscode-app`; a server that restricts origins refuses it until that origin is allowed, and the failure shows in VS Code only as a failed connection.
- On several replicas, the host must call the API through a session-routed URL (`OMNIGENT_AHP_UPSTREAM_URL`); the default, the socket's own address, only reaches sessions on the same replica.
- Sign-in fails with "Sign in to Omnigent in a browser once" for a user who has never used the web app on that server.
- VS Code offers only the protocol versions it supports; the host speaks 1.0.0 and 1.1.0.
