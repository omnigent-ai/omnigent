# omnigent-client

Python client SDK for the [omnigent](https://github.com/omnigent-ai/omnigent)
server API.

`omnigent-client` is a typed client for driving omnigent sessions over the
server's HTTP + SSE API — creating sessions, sending turns, and streaming
responses. It shares the `StreamEvent` / `SessionStreamEventType` types that the
server emits, so streamed envelopes are validated against a single source of
truth.

It is released in lockstep with the core `omnigent` package at a matching
version:

```bash
pip install omnigent-client
```

See the [omnigent repository](https://github.com/omnigent-ai/omnigent) for full
documentation.

## Checking stalled Factory tickets

On a server with Factory enabled, read the project's roles and the tickets that
have reached their configured inactivity threshold.

```python
from omnigent_client import OmnigentClient

async with OmnigentClient(base_url=server_url, headers=headers) as client:
    async for role in client.factory.iter_roles(project_id):
        session = role.get("active_session")
        print(role["name"], session["state"] if session else "no visible session")
    async for ticket in client.factory.iter_stalled_tickets(project_id):
        print(ticket["number"], ticket["stage_id"], ticket["last_position"])
```

The ticket iterator calls `GET /v1/projects/{project_id}/tickets/stalled`.
Pass `stage_id` to restrict the scan to one stage. Each request examines at most
`page_size` tickets (default 50, maximum 100). HTTP callers should pass
`next_cursor` as `after` until it is null, even on pages with empty `data`.

The server uses the board's stall clock and omits explicit waits, open asks and
cards whose linked sessions may still be working. A match is a point-in-time
observation. Check the current assignment, approvals and role activity before
handing off work. A failed activity or session lookup returns an error so a
monitor can distinguish an incomplete scan from an empty queue.
