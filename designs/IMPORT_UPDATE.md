# Updating an imported session in place

> **PROPOSED.** Nothing is built yet. Expected as two PRs: the server endpoint, then the CLI
> option. Open questions are in section 7.

## 1. Summary

`omnigent import` copies a harness session (Claude Code, Codex, and others) into Omnigent once. If
the source session keeps going, the Omnigent copy stays at the moment of import.

This design adds `omnigent import --update`. It appends only the turns the source gained since the
last import, and keeps everything else about the Omnigent session: its title, project, pins,
shares, archive state and host binding. The same server primitive can also upload a large session
in parts where a deployment caps request bodies (section 5).

## 2. Problem

The only way to pick up new turns today is `--force`. It deletes the imported conversation and
imports the transcript again (`_persist_import` with `replace_conversation_id`), so the session
loses:

- a title the user set;
- its project, unless the caller passes it again;
- pins and shares;
- any turns added in Omnigent after the import.

A plain re-import is refused with 409, so a caller can't append without destroying the copy.

## 3. Goals and non-goals

**Goals:**
- Append new source turns to an existing import, without changing anything else.
- Refuse clearly when the Omnigent copy has turns of its own since the import.
- Stay additive: `POST /v1/imports`, `--force` and current CLI output don't change.

**Non-goals:**
- Merging histories that diverged.
- Updating a session that someone continued in Omnigent.
- Picking up a source transcript that was rewritten rather than appended to. It is detected and
  refused (section 4.1).

## 4. Design

### 4.1 Record where an import ends

Positions count items in the loader's **untrimmed** list, taken before any of today's trims:
- Claude's cut of a transcript over 2 MB to its last compaction (`_items_from_last_compaction`);
- the import caps on Codex threads (`_codex_items_within_import_cap`), which #16853 also applies
  to Claude's `--full-history` as `_items_within_import_cap`;
- the CLI's resend from the last compaction after a body is refused as too large.

A trimmed import and a full one of the same transcript therefore have the same end, and crossing
a cap doesn't look like a rewrite.

`_persist_import` already labels an import with `omnigent.import.source` and
`omnigent.import.external_session_id`. It also writes:

| Label | Value |
|---|---|
| `omnigent.import.source_end` | Position just past the last source item covered by the import. |
| `omnigent.import.source_digest` | SHA-256 over the canonical JSON of untrimmed items `[0, source_end)`. |
| `omnigent.import.last_item_id` | Stored id of the last item the import appended. |

Only the CLI has the untrimmed list, so the loader reports both values alongside the items it
keeps, and `POST /v1/imports` gains optional `source_end` and `source_digest` fields. A request
without them gets no labels, like an import made before this change (section 6).

When the fields are present, the conversation row, its items and its labels, the three cursor
labels included, are written in one transaction in the conversation database. That is a new store
operation: today `_persist_import` makes separate `create_conversation`, `append` and `set_labels`
calls. So an import either has its cursor or has no items. Ownership is granted afterwards in the
Omnigent database, which can be a separate one. If that fails, `_persist_import` deletes the
conversation, as it does today. The response echoes `source_end`, which tells the
CLI the cursor was stored. In a mixed fleet an older server ignores the fields, and its response
has no `source_end`.

The three cursor labels are server-owned. `_reject_server_reserved_label_seed` gains them as new
reserved keys, so the sessions API can't set or edit them. Otherwise a client could move
`last_item_id` and get past the `diverged` check. Only these three keys are reserved:
`omnigent session import` already seeds `omnigent.import.source` at creation, and that keeps
working.

The reservation only holds once every replica has it. During a rollout an older replica still
accepts a PATCH of these labels from anyone who can edit the session. A moved cursor only misleads
updates of that one session, and most moves show up as `stale`, `diverged` or a digest mismatch.
If that window matters, columns that older code can't write would close it, at the cost of a
separate schema PR deployed first (open question 1).

The digest makes "append-only" checkable. A loader that switches to another branch, finds history
inherited from a parent session, or reads a rewritten transcript changes the prefix, so the digest
no longer matches. A loader change that alters item shapes has the same effect. Those imports are
reported as rewritten and need `--force`. If that proves common, the digest can cover source record
ids instead of item JSON.

The digest needs each loader to turn the same records into the same items. Loading twice must give
the same list, and loading after the source grows must leave the earlier items unchanged, even when
a record completes later: a tool result that arrives after its call, or a last line still being
written. Section 8 adds loader tests for this. A loader that can't promise it doesn't offer
`--update`.

### 4.2 Append endpoint

`POST /v1/imports/append`, body `{source, external_session_id, after: {source_end, source_digest},
source_end, source_digest, items}`. `after` is the state the caller read; the top-level pair
describes the source after these items.

The server finds the import by its derived id (`_import_conversation_id`). It doesn't use
`_find_existing_session`'s fallback, which reads every session carrying the external id; a session
that only ran the source natively isn't an import and can't be appended to. It requires the session
scope and owner access, as `--force` does. The batch has the bounds of `POST /v1/imports`: at most
`MAX_IMPORT_ITEMS` items and the same reassembled-size cap. The rest is one conversation store
operation in one database transaction:

1. take the conversation's row lock (`_lock_conversation`: `SELECT … FOR UPDATE`, or the write lock
   on SQLite). `append()` takes the same lock for every Omnigent write, so the check below can't
   race another server replica or a turn added in Omnigent;
2. answer 400 unless the cursor values are well formed: non-negative positions, a new
   `source_end` greater than `after.source_end`, and digests of 64 hex characters. The create
   checks its pair the same way. The advance isn't tied to the batch length, since a batch can
   be trimmed;
3. answer 409 `stale` unless `after` equals both stored labels, so the caller reloads and retries;
4. answer 409 `diverged` unless the conversation's latest item is still
   `omnigent.import.last_item_id`, which means it has turns added in Omnigent. This is one indexed
   lookup of the highest position, limit one;
5. insert the items. A compaction first in the batch is anchored to the stored last item, where
   `_anchor_compactions` would otherwise anchor it to itself;
6. write the three labels, commit, and return `{session_id, item_count, source_end}`.

Any failure rolls back the items and the labels together. `_serialize_source_import` still avoids
duplicate work within one process, but correctness doesn't depend on it.

The append answers a missing or inaccessible import with its own error code, `import_not_found`,
without saying which. It maps every denial to it: no access, too little access (a 403 from today's
access checks), and a session-scope refusal. Any other 404 means the request reached a server
without the route, for example an older replica in a mixed fleet. That covers both the framework's
bare 404 and the generic `not_found` body a server with the bundled UI gives an unknown API route
(`_is_web_ui_api_fallback_path`), so the CLI can't tell them apart by body.

### 4.3 State read

`GET /v1/imports/state?source=&external_session_id=` finds the import by its derived id and checks
the same session scope and owner access as the append. It always answers 200 on a server that has
it:
- `{session_id: null}` when there is no import of that session the caller owns;
- `{session_id, source_end, source_digest, diverged}` otherwise, with `source_end` and
  `source_digest` null for an import that has no labels.

One SQL statement reads the three cursor labels and the latest item id, selecting only those keys
and the item with the highest position (an indexed lookup, limit one). Two statements in one
transaction aren't enough: at READ COMMITTED, which the server uses on CockroachDB, each can see a
different commit. A concurrent append therefore can't make it report a divergence that isn't
there.

An import the caller can't access reads the same as no import, so the state read discloses
nothing. The normal import that follows still fails with today's access error, which does tell
too little access from none. The route never answers 404
itself, so a 404 only means an older server. This is a separate read so that `POST /v1/imports`
keeps its current 409 contract.

### 4.4 CLI

`omnigent import --harness <h> --session <id> --update`:

1. loads the item list before every trim and cap, the list positions and digests are taken from
   (section 4.1), whatever it then uploads. For Claude that is the proposed `--full-history`
   (#16853) list before its cap;
2. reads the state. With `session_id: null`, it imports the session normally;
3. stops when the import has no cursor labels, or when `diverged` is set. Both checks come before
   any other, so a session continued in Omnigent with nothing new in the source isn't reported as
   up to date;
4. compares the digest of its own `items[0:source_end]` with the stored one, and stops if they
   differ;
5. reports "Already up to date" when `items[source_end:]` is empty, without calling the append
   endpoint, which requires at least one item, as `POST /v1/imports` does;
6. otherwise posts `items[source_end:]` to the append endpoint. If that suffix is too large to
   send, it is sent in parts (section 5) or, without that, trimmed to its last compaction with the
   usual note;
7. reports one of:
   - "Updated: N new item(s)";
   - "Already up to date";
   - "Imported before updates were possible; use --force to import it again" (no cursor labels);
   - "Changed in Omnigent since the import; not updated";
   - "Rewritten since the import; use --force to import it again";
   - "Not updated: the import is gone or isn't yours" (an append `import_not_found`);
   - "This server can't update imports" (any other 404 on the state read or the append; in a
     mixed fleet this can pass once every replica has the route).

Further rules:
- `--update` can't be combined with `--force`.
- With `--last`, each session is updated independently, and the batch summary gains an "Updated"
  count.
- A session that was never imported is imported normally, with the new labels.
- The create can still answer 409 when the state read found nothing: `_find_existing_session` also
  matches a native run of the same session, which the state read leaves out. After that conflict
  the CLI reads the state once more. A second `session_id: null` ends with "Already in Omnigent;
  use --force to import it again", with no further retries.
- After a 409 `stale`, the CLI reloads and retries once.
- After a lost response, the CLI doesn't resend blindly. It reads the state and continues from the
  stored `source_end`. If that is already its own end and the digests match, the lost request
  committed, and the CLI reports it as updated. A create that did land answers the resend with 409,
  which leads to the same state read.

## 5. Large sessions (optional, same primitive)

A deployment can cap request bodies below the server's own limits. Today the CLI then resends the
session from its last compaction and prints a note. With the append endpoint, it could instead:

1. create the import from a first part, and append the rest in parts;
2. keep every part, the first one included, within `MAX_IMPORT_ITEMS` items and the server's
   session-size cap;
3. after a 413, halve that part and retry it;
4. move on only after the server confirms a part, taking `source_end` from its response, so a retry
   resumes where the server is rather than where the CLI thought it was;
5. stop sending parts when a response has no `source_end`, or an append answers a 404 other than
   `import_not_found`: an older server in a mixed fleet took the request. The CLI then reports the
   session as partly imported.

If a single item is still too large on its own:
- before anything is committed, the CLI falls back to today's behavior: the import from the last
  compaction, with its note;
- after a part is committed, it stops and reports the session as partly imported. Every part
  commits with its labels, so a later `--update` resumes from the last committed part.

This is worth doing only where such caps are common, so it can ship separately.

## 6. Compatibility

- **Additive:** new labels, a new route, a new read and a new option.
- **Older servers:** the CLI detects them by a 404 on the state read.
- **Older CLIs** don't send `source_end` and `source_digest`, so their imports get no labels.
- **Imports without labels** (made before this change, or by an older CLI). Two options:
  - **(a)** Report them as not updatable, and point to `--force`. This is the proposal.
  - **(b)** Align by content. Find the stored latest item in the loader's list. If it matches
    exactly one source item and nothing after it was added in Omnigent, append from there and write
    the labels. This needs one canonical item comparison shared by the CLI and the server.

  (b) can follow later if there's demand.

## 7. Open questions

1. Labels or columns for `source_end`, `source_digest` and `last_item_id`? Labels need no
   migration. Columns are easier to query and harder to edit by accident.
2. Should `diverged` count every item added after the import, or only user and agent turns?
   For example, should a title change or a compaction made in Omnigent count?
3. A separate `/imports/append` route, or a `mode` field on `POST /v1/imports`?
4. Does the host-mediated `/imports/local` path need updates too, or only the CLI?

## 8. Tests

- **Server** (`tests/server/routes/test_imports.py` and the conversation store tests):
  - append after the recorded end, keeping the session's id, title, project, pins, shares,
    archive state and host binding;
  - malformed cursor values on the create and the append: a negative position, an end that
    doesn't advance, a digest that isn't 64 hex characters;
  - the `stale` and `diverged` conflicts;
  - two appends racing with the same `after`: one wins, the other gets `stale`;
  - an Omnigent turn and an append under the shared lock: when the turn commits first, the append
    gets `diverged`; when the append commits first, it succeeds and the turn follows it;
  - the state read against a concurrent append returns labels and latest item from one
    transaction, never a false `diverged` (conversation store test);
  - a failed insert leaves the items and the labels unchanged;
  - a create with the new fields stores its items and labels together, and echoes `source_end`;
  - the sessions API route refuses the three cursor labels on create and PATCH, and still
    accepts the `omnigent.import.source` seed; the existing seeding check in
    `tests/host/test_cli_session_import.py` stays as it is;
  - the session scope and owner checks, on the append and the state read; on the append, no
    access, too little access and a scope refusal all answer `import_not_found`;
  - the state read for an import the caller can't access answers like no import;
  - an empty append is refused;
  - a session that only ran natively can't be appended to;
  - a batch over the item or size cap is refused;
  - the state read for no import, an import without labels, and a labeled import;
  - a compaction first in an appended batch;
  - `--force` and plain 409 unchanged.
- **Loaders** (`tests/test_session_import.py`), for each harness that offers `--update`:
  - loading twice gives the same items;
  - after the source grows, the earlier items are unchanged, including a tool call whose result
    arrives later and a last line still being written.
- **CLI** (`tests/cli/test_import.py`):
  - up to date, without calling the append endpoint;
  - N new items;
  - a lost append response: the CLI reads the state, and reports the update as done when the
    stored end is its own, or continues from the stored end otherwise;
  - a native run of the session: no import, a create conflict, then no import again ends with
    "Already in Omnigent";
  - a mixed fleet: the state read on a new server, then a 404 on the append, both bare and with the
    generic `not_found` body;
  - an append's `import_not_found`;
  - an import without cursor labels, and a diverged import with nothing new in the source: both stop
    before "Already up to date";
  - a trimmed import, then an update: the slice uses untrimmed positions;
  - a rewritten prefix, such as a switched branch or newly found inherited history;
  - diverged;
  - a session never imported, and an older server;
  - `--update` with `--force` is a usage error;
  - a batch with mixed outcomes;
  - if section 5 is taken: part uploads after a 413, an oversized first part, a single item too
    large before and after a committed part, resuming from the server's `source_end`, and a
    response without `source_end` from an older server.
