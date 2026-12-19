# Event-loop best practices

Each Omnigent server process serves every HTTP request, WebSocket message, SSE
stream and runner or host connection from one asyncio event loop. While code
holds that loop, nothing else on the replica runs: other users' requests,
stream deltas, heartbeats and health checks all wait. Use this guide when
designing or reviewing server code. It is the event-loop reference for Polly
and its reviewers.

## Review contract

**Scope.** Code that runs on the server's event loop: `async def` functions in
`omnigent/server/**` and `omnigent/runtime/**`, plus every synchronous function
they call directly, including stores, registries, routers, policy engines,
spec loaders and middleware. Coroutines started with `asyncio.create_task`,
loop callbacks, and ASGI middleware run on the loop too. A call is off the loop
only inside `asyncio.to_thread`, `to_thread_joined`, `loop.run_in_executor`,
a subprocess, or a genuinely async driver.

**Required** rules are blocking when the PR adds or moves the work onto a loop
path, or makes existing loop work scale with a larger input. Apply them to
added and changed code only. Unchanged code, tests, scripts, docs, and CLI
code that never runs in the server process are out of scope. A finding on
existing code the PR does not touch belongs in non-blocking notes.

**Evidence first.** Follow the call into its definition before claiming I/O
or scaling: name the `async def` caller, the chain of synchronous calls, the
blocking call (a SQL statement, a file read, a network request), and the input
that makes it grow. Awaiting a genuinely async API is not a finding. Do not
report a guess about what a function might do.

**Clearing a blocker.** A finding clears when the PR shows one of:
- for CPU or in-memory work, the work is bounded and small, with the bound
  named (a `limit` cap, a size cap, a fixed-size key lookup) and its cost on
  the loop stated. A bound doesn't clear synchronous I/O: even a one-row read
  blocks the loop for as long as the database takes, so it must leave the loop;
- the work runs off the loop, safely under rule 4, and does not scale with an
  unbounded collection (rule 3);
- a test proves it: an end-to-end test where a concurrent `/health` request
  answers quickly while the operation runs with its dependency slowed, a test
  that attributes SQL statements to threads and expects none on the loop
  thread, or, for a duplicate read or a query bound, a statement-count test
  (`tests/_helpers/statements.py`). A count alone doesn't show which thread
  ran a statement.

**Small constant work is non-blocking:** an in-memory lookup, a primary-key
read on a path that already offloads its store work, or encoding a few
kilobytes of JSON.

## Rules

### 1. Synchronous I/O on the loop (Required)

No blocking I/O in `async def` code or anything it calls synchronously:
- store, SQLAlchemy or other database calls, including those made inside
  registries, routers and other helpers;
- synchronous HTTP (`httpx.Client`, `requests`, `urllib`) and gRPC stubs;
- file and filesystem work: `open`, `Path.read_text`, `os.walk`, `glob`,
  `os.stat`, and imports or module lookups that search the filesystem;
- `subprocess.run` and other process waits, and `time.sleep`;
- `threading.Lock` or other blocking waits shared with worker threads, and
  `Future.result()`.

Many small calls that release the GIL, such as `os.stat`, `os.path` checks,
small file reads or `importlib` finders in a loop, are blocking too, even when
each takes microseconds on an idle server. Under GIL contention each one costs
up to the interpreter's switch interval, about 5 ms, so a few hundred of them
hold the loop for seconds. They're blocking when their count grows with the
input or they run on every request.

### 2. CPU on the loop that grows with input size (Required)

No parsing, encoding or building on the loop over input whose size is not
small and bounded:
- JSON or YAML parse and encode, including `json.loads` of a runner or tool
  response, and `yaml` loaders;
- FastAPI's `jsonable_encoder`. An async route that returns a pydantic object
  with no `response_model` is encoded this way on the loop; with one, FastAPI
  still validates and renders the whole value there;
- `model_validate`, `model_dump` or per-item model builds over a collection;
- compression, hashing, regex, sorting or diffing over a payload.

A page capped at about 100 small rows, or a payload of a few kilobytes, is
small. A whole file, a full runner or tool response, a log, or an unbounded
tree is not. Fixes:
- forward the upstream bytes instead of parsing and re-encoding them;
- encode with pydantic-core (`model_dump_json`) instead of `jsonable_encoder`.
  That's much cheaper, but it still runs on the loop and grows with the
  input, so the payload must also be small or the encode must move off the
  loop;
- encode once per message, not once per viewer;
- move the work off the loop under rules 3 and 4.

Moving a C-level parse or encode of a large payload to a worker thread does
not free the loop. `json.loads`, `json.dumps` without `indent`, and `orjson`
hold the GIL for the whole call, so with the call in a worker thread the loop still
stalls for the full parse time. For those calls the fix is to parse or
encode less: forward the bytes, drop a duplicate decode, request fewer
fields, or skip a re-encode. An offload alone doesn't clear the finding.
A worker thread still helps pure-Python work, such as walking parsed data,
which yields the GIL every switch interval.

### 3. Work that grows with an unbounded collection, even off the loop (Required)

No new per-request, per-connect, per-message or per-tick work that reads,
builds or serializes everything an owner has: every child or descendant
session, every item, event, terminal or resource, every member of a tree.
**Offloading does not fix this.** Pure-Python work in a worker thread holds
the GIL for most of its run, so the loop has to compete for it: every
callback waits longer, and the loop's latency grows with the work. Bound the
work instead:
- paginate or cap it, with an index that bounds the rows scanned;
- keep incremental or cached state with a clear invalidation point;
- forward bytes without parsing them;
- compute the answer from a bounded query, such as a count or an existence
  check.

Hot paths include session create, get and list; events and streams; message
post; MCP calls; runner and host connect; and every poll or timer tick.

### 4. Offloaded work that outlives its request (Required)

`asyncio.to_thread` keeps running after the awaiting request is cancelled, for
example when the client disconnects. That is harmless for a read whose result
is dropped, or for one independent write that may as well finish. It breaks an
invariant when:
- the caller holds a lock or another serialization point that it releases on
  cancellation while the worker still runs, so the next request overlaps it;
- cleanup, a retry or an undo path runs on cancellation and assumes the work
  has not happened, or has finished;
- several writes must land in order.

In those cases use `to_thread_joined(work)` from
`omnigent/inner/_subprocess_lifecycle.py`, which runs `work` in a worker and
waits for it even if the caller is cancelled. `await_joined` does the same
for an awaitable that is already off the loop or asynchronous; it doesn't
offload anything itself.

### 5. Duplicate reads on a hot path (Required)

Do not read the same row or store object twice within one request, WebSocket
message or event hop on a hot path, for example loading the conversation in
the route and again in a helper it calls. Pass the loaded object down, or
reuse a request-scoped cache. A second read for a fresh value, such as one
taken under a lock, is not a duplicate when the reason is stated.

## Server background jobs (Required)

Do not add server-side periodic tasks, sweeps, backfills, polling loops or
repeated timer work, including new work on an existing scheduler poll. They add
steady load on every replica and complicate mixed-fleet behavior and races,
even when they run off the event loop. Prefer work inline on an existing request,
fire or event path with an indexed or LIMIT-capped read, lazy work on access,
or reuse of an existing mechanism. Otherwise, the PR description must include an
explicit maintainer-approved justification; a default-off flag alone is not enough.

This rule does not flag correctness-only modifications to existing jobs,
bounded one-shot per-request tasks tied to and joined with the request or its
teardown, or client-side and CI jobs. Other safety rules still apply.

## Remedies

Prefer, in this order:
1. **Cut the work.** Bound the read, cache an expensive recompute, forward
   bytes instead of re-encoding them, encode once for every viewer, or pass a
   loaded object down instead of reading it again.
2. **Move it off the loop with a bound.** Use `to_thread_joined` for writes
   and lock-held work, and `asyncio.to_thread` for read-only work. This is
   only a fix when the work is bounded (rule 3).

Never mask a stall with a rate limit, a throttle, a longer poll interval, a
smaller page than the product needs, or a skipped feature. Those change the
workload, not the cost.
