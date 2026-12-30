# Revision reference

What an uploaded revision declares beside its page. Read it before writing a revision's
`capabilities`, `collections`, `collection_scopes`, `collection_defaults`, `constraints`, `actions`,
`guide` or `automation`. A revision derived with `base_revision_id` carries over each field you leave out.

## Declarations

- `capabilities`: only what the page uses, from `data.read`, `data.write`,
  `sessions.read` and `tickets.read`. `tickets.read` lets the page read its
  Factory project's tickets, only while the space is that project's Home tab. Actions need no capability, only an entry in `actions`.
  Your own writes with `sys_space_records` also need the published revision to
  declare `data.write`, even when the page itself only reads.
- `collections`: collection name (`[a-z0-9][a-z0-9_-]*`, at most 16) to the
  JSON Schema each record must match. Supported keywords: `type`,
  `properties`, `required`, `additionalProperties`, `items`, `enum`,
  `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, `minLength`,
  `maxLength`, `minItems`, `maxItems`, `minProperties`, `maxProperties`,
  `title`, `description`, `default` and `$schema`. `format`, `pattern`, `$ref`
  and combinators such as `oneOf` are refused; leave them out and keep the
  other checks. A published collection's schema cannot change: add a new
  collection instead.
- `collection_scopes` (optional): `{name: "viewer"}` for collections where each
  person keeps their own records (progress, notes, settings); others are
  `"shared"`, one set everyone reads. Anyone who can view the space writes their
  own viewer records, and no one else, the owner included, reads them; the page
  and the SDK use them like any collection. A scope can't change once published.
  Rules apply within one viewer's records, and a `reference` must stay within
  one scope. Your own `sys_space_records` calls reach only your viewer records.
- `collection_defaults` (optional): `{"<collection>": [{"id", "value"}]}`, the
  records someone who uses the space as a template starts with (shared
  collections only). They must match the schemas and keep the rules, and a
  reference must point at another default. A template's live records are never
  shared with its users: put what they should start with here.
- `constraints`: rules across records, each with a `name`, a `kind` and an
  optional `message` shown when a write breaks it:
  - `max_records`: `collection`, `max`, optional `where` (`{field: value}`).
  - `unique`: `collection`, `fields` (1–3 top-level fields).
  - `reference`: `collection`, `field`, `target` (a collection), `on_delete`
    `restrict`, `cascade` or `unset`.

  Rules keep their state in one 30 KiB record: about 30 bytes plus the record
  ID for each value a `unique` rule holds, and, while a write runs, that
  write's record. So a `unique` rule's collection fits fewer records than its
  limit when IDs are long, and one record in a ruled collection must stay well
  under 30 KiB; past that a write fails as over capacity. Keep IDs short there.
- `actions`: what a person can ask the space session for, each
  `{"name", "description", "params"}`. `name` is like `run_card`;
  `description` tells the agent what to do; `params` is an optional JSON Schema.
- `guide`: Markdown for agents: what the collections mean, conventions and
  common tasks.
- `automation` (optional): `{"name", "prompt", "schedule"}`, the automation
  the space's ⋯ menu offers under **Create automation**, for work that
  should run on a schedule (refreshing data, a daily scan). The viewer reviews
  and saves it. Write `prompt` for the agent that runs it, without naming the
  space: Omnigent adds the space's name, ID and the space skill
  instruction. `schedule` is an optional RRULE such as
  `FREQ=WEEKLY;BYDAY=MO;BYHOUR=8;BYMINUTE=0`. Prefer this to an automation
  button on the page.

## Record shape and change notices

- Limits: a record is at most 32 KiB of compact JSON, a collection holds at most 1,000 records, a space has at
  most 16 collections, and a `list` page takes 1 to 200 records.
- A `list` page reads every record it returns. On a store that reads records one at a time, a page of 50 small
  records makes about 50 reads, so a page loads faster from a few records than from many tiny ones.
- `data.v1.changes` reports the collections that moved, not the records. Without live push, a watch re-reads its
  first page after any change to its collection; with live push, a change notice names the records that moved,
  and a watch re-reads only when its records differ. So keep a record that changes often out of a collection of
  many records that rarely change, or each write to it makes every watcher re-read the others.
- There is no partial update: `replace` stores the whole value as a new version, and a live record keeps every
  version in its history. A large record that changes often adds a full copy of its value on every change, and
  two writers of one record get `CONFLICT`, so don't pack items that are edited separately into one record.
