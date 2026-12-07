# Factory ticket cost

Ticket properties show approximate cost from a completed attribution snapshot, including its stored date range and limitations.

## Sub-features

- `cost-property`: human Viewers read an exact stored ticket allocation.
- `cost-details`: stored UTC dates, calculation time and approximation limits.
- `cost-unknown`: missing/partial/damaged data stays unknown; known zero is retained.
- `cost-refusal`: cached amounts disappear after denied access; manual retry reads only.

## How to get to it (user POV)

Open a ticket from a Factory board or direct link with beta availability. Choose
Ticket cost in its properties to inspect the completed thirty-day snapshot.
The details explain the allocation and include Retry cost read.

## Driving it with the repro environment

Preconditions: Factory/beta is available, a project and ticket exist, and the
backend contains the additive cost route. Run `just dev` from this checkout,
using the shared local database. A priced example needs a completed attribution
snapshot; missing snapshots must display Cost unavailable.

Open an existing ticket and inspect Ticket cost. Choose it to compare stored UTC
window and calculation time. Retry must only read the last completed snapshot:
it must not calculate spend or change unsent description/comment drafts. Revoke
access in an authorized test project and confirm cached amounts disappear.

Existing snapshot cases cover exact lookup budget, known zero, partial/corrupt
rows and replacement. The HTTP journey covers Viewer permission, project scope
and missing snapshots. Existing board scenarios cover exact reads, stored dates,
unknown amounts, no calculation on open and cache refusal.

## Gotchas

The estimate allocates root session-day costs by ticket activity and overlapping
links; it is not lifetime linked-session spend. Reads check head, exact ticket
group and head again, without listing groups or scanning source sessions. An
Editor refresh is a separate explicit calculation. Missing groups are zero only
in a complete undamaged generation. Older servers lacking the additive route
leave cost unavailable. Serena's Summary tables are a separate surface.
