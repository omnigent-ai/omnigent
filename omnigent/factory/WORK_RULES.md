# Factory work rules

The owner can save a versioned rule document through
`PATCH /v1/projects/{project_id}/factory/settings`, with a `work_rules` field.
The existing human-only settings route and owner-only setting permissions apply.
Managers and agent sessions cannot change it. All project readers can inspect
its canonical form through `GET /v1/projects/{project_id}/factory`.

This document prepares a common policy representation. Ticket filing,
classification, completion-stage moves and sign-off authority retain their
existing behavior. Landing decisions remain advisory. Start instructions are
text guidance and grant no permission. The legacy `factory.kinds` setting still
controls only the safe plain-text index; saving `work_rules` does not reindex
existing tickets or change that index's allowlist.
The API stores and returns start instructions; session instruction delivery is
left to a later change.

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
- `file_by`: `existing_editors` by default, or `owner`. This is policy data for
  later consumers; it does not change ticket filing permissions today.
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
