# Factory ticket owner

Choose an existing project member to own a ticket without changing its requester, role Assignee or access.

## Sub-features

- `owner-property`: recorded responsibility and read-only fallback.
- `owner-picker`: human Managers page existing project people only while open.
- `owner-conflict`: compare-and-swap rejects stale choices and requires reload.
- `owner-preservation`: edits, stage changes and comments keep the owner; handoffs audit before/after/actor.

## How to get to it (user POV)

Open a Factory ticket from its board or direct link. Owner is in ticket properties;
Requested by and role Assignee remain separate. When deployment has enabled
handoffs, a Manager opens Owner to choose an existing project member.
Viewers, Editors, older servers and deployments awaiting rollout are read-only.

## Driving it with the repro environment

Preconditions: Factory is available, the project exists and all its ticket
writers run the owner-preserving version. The existing ticket-filter migration
(`7a1d9c4e82b6`) must already be applied: current readers load the stored owner,
and writers already require these columns. Run `just dev` from this checkout,
using the shared local database. Use an existing project and ticket. Handoffs
default off: only after the writer rollout below, the operator includes
`factory_owner_handoffs` alongside `factory` in `OMNIGENT_FEATURES`. It is a
server flag, not a browser override or project setting.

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
Roll out in two phases. First deploy this change's owner-preserving writers to
**every** server, worker and other application sharing the database, leaving
`factory_owner_handoffs` off everywhere. Before that upgrade completes, both
candidate discovery and handoff commands refuse requests, and the UI is read-only.
Then explicitly enable the flag. Settings advertise its current availability;
the service independently checks it on every handoff, even with cached UI settings.

After any handoff, the rollback floor is this change's owner-preserving writers
and existing owner column (`7a1d9c4e82b6`). Disable the handoff flag to pause new
assignments, but keep all ordinary writers at or above that floor. Disabling it
does **not** make rollback to an ownership-resetting writer safe: title, stage
and other edits must still preserve assignments already stored. Such an older
binary must not receive database writes. No deployment or flag activation is
performed by this change.

A failed reload keeps choices blocked, including after closing and reopening
the entire ticket panel. Only a successful ticket read clears that requirement;
cached data and failed reads do not. Legacy NULL
owners and candidate-list refinements are separate non-blocking follow-ups.
