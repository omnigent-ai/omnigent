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
- Picking up a source transcript that was rewritten rather than appended to.

## 4. Design

### 4.1 Record where an import ends

`_persist_import` already labels an import with `omnigent.import.source` and
`omnigent.import.external_session_id`. It also writes:

| Label | Value |
|---|---|
| `omnigent.import.source_end` | Position in the loader's full item list just past the last imported item. |
| `omnigent.import.last_item_id` | Stored id of the last item the import appended. |

For an import trimmed to its last compaction, the loader also reports where the kept items start.
`source_end` then counts from the start of the full list, so a trimmed import and a full one line
up the same way.

### 4.2 Append endpoint

`POST /v1/imports/append`, body `{source, external_session_id, after, items}`.

It runs under the same per-source lock as `POST /v1/imports` (`_serialize_source_import`). The
server:

1. finds the import with `_find_existing_session`, and requires owner access, as `--force` does;
2. answers 409 `stale` unless `after` equals `omnigent.import.source_end`, so the caller reloads
   and retries;
3. answers 409 `diverged` unless the conversation's latest item is still
   `omnigent.import.last_item_id`, which means it has turns added in Omnigent;
4. appends the items. A compaction first in the batch is anchored to the stored last item, where
   `_anchor_compactions` would otherwise anchor it to itself;
5. updates both labels in the same transaction, and returns `{session_id, item_count, source_end}`.

### 4.3 State read

`GET /v1/imports/state?source=&external_session_id=` returns `{session_id, source_end, diverged}`
for the caller's own import, or 404. This is a separate read so that `POST /v1/imports` keeps its
current 409 contract.

### 4.4 CLI

`omnigent import --harness <h> --session <id> --update`:

1. loads the transcript as a normal import does, honoring `--full-history`;
2. reads the state, then posts `items[source_end:]` to the append endpoint;
3. reports one of:
   - "Updated: N new item(s)";
   - "Already up to date";
   - "Changed in Omnigent since the import; not updated";
   - "This server can't update imports" (a 404 on the new routes).

Further rules:
- `--update` can't be combined with `--force`.
- With `--last`, each session is updated independently, and the batch summary gains an "Updated"
  count.
- A session that was never imported is imported normally.

## 5. Large sessions (optional, same primitive)

A deployment can cap request bodies below the server's own limits. Today the CLI then resends the
session from its last compaction and prints a note. With the append endpoint, it could instead:

1. create the import from a first part;
2. append the rest in parts, halving the part size after a 413.

A crash partway leaves a shorter import, and a later `--update` completes it. This is worth doing
only where such caps are common, so it can ship separately.

## 6. Compatibility

- **Additive:** new labels, a new route, a new read and a new option.
- **Older servers:** the CLI detects them by a 404 on the new routes.
- **Imports made before this change** have no `source_end` label. Two options:
  - **(a)** Report them as not updatable, and point to `--force`. This is the proposal.
  - **(b)** Align by content. Find the stored latest item in the loader's list. If it matches
    exactly one source item and nothing after it was added in Omnigent, append from there and write
    the labels. This needs one canonical item comparison shared by the CLI and the server.

  (b) can follow later if there's demand.

## 7. Open questions

1. Labels or a column for `source_end` and `last_item_id`? Labels need no migration. A column is
   easier to query and harder to edit by accident.
2. Should `diverged` count every item added after the import, or only user and agent turns?
   For example, should a title change or a compaction made in Omnigent count?
3. A separate `/imports/append` route, or a `mode` field on `POST /v1/imports`?
4. Does the host-mediated `/imports/local` path need updates too, or only the CLI?

## 8. Tests

- **Server:**
  - append after the recorded end;
  - the `stale` and `diverged` conflicts;
  - the owner check;
  - a compaction first in an appended batch;
  - both labels written atomically;
  - `--force` and plain 409 unchanged.
- **CLI:**
  - up to date;
  - N new items;
  - diverged;
  - an older server;
  - `--update` with `--force` is a usage error;
  - a batch with mixed outcomes;
  - part uploads after a 413, if section 5 is taken.
