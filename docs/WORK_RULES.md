# Factory work rules

Owners edit approvals through the Factory settings API. Owners and Managers can
edit ticket kinds. All project readers can inspect work rules in the settings
view and `project_get`. These rules guide sign-off requests; they do not grant
permission to push or merge, change label permissions, or block stage moves.

## Format 3

Storage uses `format: 3`, with `kinds` and `approvals` lists. Both lists may be
empty. Each kind has a stable lowercase `id`, a nonblank display `name`, and
optional `start.instructions` of up to 512 UTF-8 bytes. Kind IDs are the values
of the existing `kind` ticket label; renaming a kind preserves its ID.

Each approval has a server-assigned `id`, a display `name`, `ask_at` (`start` or
`completion`), optional `approvers`, and a nonempty `when` list. Every saved
approval is active. There are no Optional or Paused approvals.

Conditions in `when` are alternatives. Within one condition, all filters must
match: requester, kinds or `no_kind`, risk, label checks, and stages. An absent
or empty stage list matches any stage. Only current non-end stage IDs can be
saved. Missing or now-complete stage IDs are ignored on read; if none remain,
that condition matches any stage. An approval's stage must be cleared from its
conditions before the stage can be removed or made an end stage.

With stages selected, `start` means asking on entry before work there starts;
`completion` means asking before leaving the stage. Ask in a separate write
while the ticket is still in that stage, then move it in a later write. If a
write moves and raises an ask together, routing considers sign-offs owed at
both the source and destination. An unresolved Technical review can remain
an owner-directed ask after leaving its stage. The panel otherwise follows
the ticket's current stage and recorded decisions.

For example, the canonical stored approval for a review stage is:

```json
{
  "id": "approved",
  "name": "Technical review",
  "ask_at": "completion",
  "when": [{ "stages": ["review"] }]
}
```

Configured approvers sign through the ticket approval action. Label changes do
not count as those decisions. For approvals without configured approvers,
existing sign-off authority still applies. Commit approvals name a full commit
SHA; recording one does not verify that it is the current pull request head.

## Conversion and the compatibility window

Reads convert saved formats 1 and 2 to format 3. Optional approvals are removed;
paused approvals become active. A format-1 approval whose kinds were all retired
is removed rather than becoming an all-ticket requirement. `key` becomes `id`.
Technical review gains the project's review stage when one exists, keeping its
timing and approvers. Saves write only format 3.

For one release, API approval documents and panel rows also return `key` equal
to `id`, `enabled: true`, and `required: true`. These fields are response aliases
and are not stored. Requests accept either `id` or the old `key`, or both when
they match; only a mismatch is refused. During the compatibility window, approval
rule requests may also carry `enabled: true` and `required: true`; false values
are refused. New approval creation still lets the server assign its ID. The
approval-limit response also retains `confirmation_key` next to `confirmation_id`. These compatibility aliases are deprecated and will be
removed in 0.30.0.

A format-2 editor write gets a reload conflict instead of replacing the saved
rules, so an older tab cannot silently discard stage conditions. New editors
remove response aliases before sending the canonical document.

## Unreadable rules and repair

Settings and `project_get` still return an actionable `work_rules_error` and
`work_rules: null` when the stored rules cannot be read. Pending sign-offs then
include `owner-ok` unless the ticket already has it. New sign-off asks route to
the project owner, including legacy asks without a recorded routing event. The
sign-off panel refuses with a conflict rather than displaying an empty list.
While `owner-ok` is still owed, an agent's new ask goes to the project owner even
if its question names someone else. `ask_options` are refused because choices
require an ordinary question ask. Leave out choices until the owner repairs the
policy. This is ask routing, not a block on ticket completion. Ordinary replies
retain their existing ask semantics; a named non-owner cannot clear a Technical
review ask.

Only the owner can repair approval configuration. Invalid writes leave the saved
rules unchanged; unrelated settings remain editable. Unknown fields and versions
are refused. The registry and approval lists each have a 12,000-character storage
budget, and the complete project configuration retains its existing size limit.
