# Factory work rules

The owner can save a versioned rule document through
`PATCH /v1/projects/{project_id}/factory/settings`, with a `work_rules` field.
The existing human-only settings route and owner-only setting permissions apply.
Managers and agent sessions cannot change it. All project readers can inspect
its canonical form through `GET /v1/projects/{project_id}/factory`.

The advisory sign-off decisions, ask routing and router guidance read the same
validated policy. Ticket filing, classification authority, completion-stage
moves and sign-off authority retain their existing behavior. No production
action calls the landing helper. Start instructions are delivered beside identity
instructions as owner-written guidance: they may narrow the mandate but never
widen it, authorize an action or remove a structured gate.

Subsequent ticket writes use effective validated `work_rules.kinds` for the plain
index allowlist; invalid rules project no kind. Without work rules, legacy
`factory.kinds` retains its existing behavior. Existing projections are not
backfilled. Exact spelling still applies: `Bug` and ` bug ` remain unindexed.
Policy lookup alone strips whitespace and lowercases kind IDs. Raw labels remain
unchanged. Index normalization needs a separate reindex plan.

## Document

`format` must be the integer `1`. `kinds` is an ordered registry of up to 32
unique IDs. Keep the nine built-in IDs: `feature`, `bug`, `chore`, `design`,
`docs`, `ops`, `fix`, `perf` and `ux`. A minimal document lists each with its
`id` and `name`; omitted fields receive their compatibility defaults.

Each kind has these fields:

- `id`: a stable lowercase ID matching `[a-z][a-z0-9_-]{0,63}`, stored as the
  value of the existing `kind` ticket label.
- `name`: a nonblank display name of up to 80 characters. Changing it does not
  change requirements.
- `file_by`: `existing_editors` by default, or `owner`. This remains policy data;
  it does not change ticket filing permissions.
- `start`: an object with `instructions`, at most 512 UTF-8 bytes of guidance.
- `land`: an object with `owner` and `non_owner` profiles. Each explicit profile
  contains `allowed` (a boolean) and a unique `requires` list drawn from
  `approved`, `product-ok`, `risk-ok` and `owner-ok`. Review (`approved`) is
  mandatory even when a profile blocks landing.

For example, append this entry to the complete registry to register a custom
kind whose non-owner profile has not yet been chosen:

```json
{
  "id": "incident",
  "name": "Incident",
  "start": {"instructions": "Investigate within the authorized scope."}
}
```

Its canonical `land.owner` is `{"allowed": true, "requires": ["approved"]}`,
and `land.non_owner` is `null`. Null means unconfigured and blocked for
non-owner landing. The owner may choose that profile once. An explicit blocked
profile is different: it cannot later become allowed through an ordinary edit.

## Compatibility and changes

Without `work_rules`, all nine IDs are described using today's defaults. Owner
requests require review; non-owner `fix`, `perf` and `ux` require review;
non-owner `feature` additionally requires product approval. The other five
built-in kinds stay blocked for non-owner landing in the advisory decision.
Risk and outside-requester owner approval remain separate cumulative gates,
with their existing givers and commit requirements. Arbitrary ticket labels
remain accepted by the existing protected-label rules.

The four recognized landing kinds have explicit profiles from the start, as do
the other built-in defaults. Replacement documents cannot remove kinds, revert
an explicit profile to unconfigured, remove required sign-offs, reopen a blocked
profile, or widen `file_by`. Such changes need a later reset flow. A replacement
may strengthen requirements or rename a display name. An adopted document
cannot be deleted to restore defaults. Updates check the current policy under
the project lock, including a custom kind's one-time initial profile choice.

Unknown fields, versions, requirements and malformed values fail validation;
there is no permissive fallback for invalid stored rules. Policy lookup of an
unknown kind returns an actionable error and does not change ticket labels.
The canonical document must fit in 12,000 JSON-escaped characters, and the whole
project config must still fit its existing 64 KiB limit. Validation failures
leave the stored document unchanged.

## Invalid stored policy and repair

Version 1 retains its original nine required IDs even if later versions add new
built-ins. Unknown versions and malformed stored documents block landing.
Settings reads still succeed, with `work_rules: null` and an actionable
`work_rules_error`. Landing advice stays blocked and reports the problem. Pending sign-offs contain
the existing human sign-off requirements from before work rules, so an invalid
document cannot drop product approval. Landing diagnostics never reroute questions or
prevent an ordinary reply from answering them.
The condition is logged once per document fingerprint, with a bounded cache.

Only the owner may submit a complete, valid replacement. If the previous policy
cannot be validated, no last-valid policy is assumed: the replacement must set
`file_by` to `owner` for every kind, block both landing profiles and retain all
four requirements. Removing the invalid document is refused. This conservative
repair does not grant a policy relaxation; that still needs the later reset flow.
Unrelated settings remain editable under their existing permissions.

Saving the default landing profiles preserves the same advice, asks and router
text as having no rules, including tickets without a kind. Absent and saved-default policy keep
the existing unknown-kind advice. Non-default configured policy blocks unknown
and empty kinds, including owner-requested tickets and repaired strict policy. Start guidance uses its own
`project_start_guidance` wrapper with the same defusing and UTF-8 bounds.
