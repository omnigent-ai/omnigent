# Factory ticket owner

## How to get to it

Open a Factory ticket. Its Owner property records responsibility separately
from Requested by and the role Assignee. Project Managers and Owners can open
the picker and choose an existing project member; Viewers and Editors can read
the owner. The picker pages candidates only while open and cannot grant access.

## Contract and compatibility

The human-only owner command requires the previously observed owner. It checks
caller and target membership again under the existing project/ticket lock,
returns a conflict for stale changes, and audits the authenticated actor and old
and new owners. A no-op writes no event. Ordinary ticket edits, stage changes
and comments preserve responsibility. Requester and sign-off routing are
unchanged. There is no schema migration.

All ticket writers must be upgraded before owner handoffs are used: an older
writer resets responsibility to requester. Rollback must retain the preserving
writer behavior. Older servers omitting owner_id show a read-only unavailable
property. A stale picker requires an explicit ticket reload before a new choice.

## Verification

The existing writer and HTTP scenarios cover preservation, human Manager
authority, fresh target membership, conflicts, handback and audit/no-op behavior.
The existing board scenarios cover candidate pagination, stale reload/retry,
compare-and-swap payloads, drafts and read-only fallbacks.

Run `just dev` from this checkout. Open an existing Factory ticket and inspect
Owner, Requested by and Assignee. On a project with eligible existing members,
open Owner and inspect the list without changing grants. With a second manager,
verify a stale picker requires reload and that unrelated unsent drafts remain.
