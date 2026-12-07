# Factory ticket owner

Choose an existing project member to own a ticket without changing its requester, role Assignee or access.

## Sub-features

- `owner-property`: recorded responsibility and read-only fallback.
- `owner-picker`: human Managers page existing project people only while open.
- `owner-conflict`: compare-and-swap rejects stale choices and requires reload.
- `owner-preservation`: edits, stage changes and comments keep the owner; handoffs audit before/after/actor.

## How to get to it (user POV)

Open a Factory ticket from its board or direct link. Owner is in ticket properties;
Requested by and role Assignee remain separate. A Manager opens Owner to choose
an existing project member. Viewers, Editors and older servers are read-only.

## Driving it with the repro environment

Preconditions: Factory is available, the project exists and all its ticket
writers run the owner-preserving version. The existing ticket-filter migration
(`7a1d9c4e82b6`) must already be applied: current readers load the stored owner,
and writers already require these columns. Run `just dev` from this checkout,
using the shared local database. Use an existing project and ticket.

Inspect Owner and open its picker without changing any grant. Only existing
members appear, paged with More people. On a project with eligible test members,
change responsibility and confirm requester/access are unchanged. A stale
picker requires explicit Reload ticket before choosing again. Unsent description
and comment drafts remain mounted. Viewers/Editors cannot change the owner.

The existing writer/HTTP scenarios cover preserved ownership, human Manager
access, fresh target membership, stale changes, handback, no-op and audit. The
existing board scenarios cover paging, CAS payload, conflict reload/retry,
drafts and read-only fallbacks. A single-user real demo can inspect the controls
without performing a handoff; multi-user behavior is exercised by those tests.

## Gotchas

Ticket ownership grants no sign-off or project authority. Candidate listing
never creates or upgrades a grant, and the write rechecks target eligibility.
Every writer must be upgraded before handoffs are used: older writers reset
owner to requester. A failed reload keeps choices blocked, including after
dismissing and reopening the picker. Rollback retains the existing columns and
owner-preserving behavior. Legacy NULL
owners and candidate-list refinements are separate non-blocking follow-ups.
