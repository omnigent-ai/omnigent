# Factory ticket cost

## How to get to it

On a Factory project with beta availability, open a ticket. Its properties show
an approximate cost from the existing completed thirty-day attribution snapshot.
Choose the value for the stored UTC range, calculation time and limitations.
A missing group in a partial generation is unknown rather than zero.

## Data and access

Human project Viewers can read a ticket's cost. The read checks project and
Factory access and ticket membership, then reads the completed head, one exact
generation/ticket group and the head again. A replaced head refuses the read.
Opening a ticket never scans source sessions, pages through groups or builds a
snapshot. Retry reads the last completed result; an Editor must explicitly
refresh attribution when no completed snapshot exists.

Allocation is approximate: root session-day spend follows ticket activity and
then overlapping links. It is not the lifetime total of linked sessions.
Missing, damaged and skipped data remain explicit. Refusals hide cached amounts.
Older servers without the additive route leave the cost unavailable.

## Verification

The existing Factory board scenarios cover the exact read, stored dates, unknown
amount, no refresh write and hidden cache after refusal. Snapshot tests cover the
exact lookup budget, known zero, partial/corrupt rows and replacement; the route
journey covers Viewer access, project scope and missing snapshots.

From this checkout run `just dev` for a backend containing the new route. Open an
existing ticket in a Factory project with a completed attribution snapshot and
inspect Ticket cost. Compare its displayed window with the calculation time;
retry must not calculate a new snapshot or change description/comment drafts.
