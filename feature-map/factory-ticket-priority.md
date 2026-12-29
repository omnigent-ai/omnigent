# Factory ticket priority

People can set a ticket's priority through REST or Factory tools and read a stage
in work order: Urgent, High, Medium, Low, then none.

## Sub-features

- `priority-dropdown`: editors use the same dropdown format as Stage and Assignee; readers see a badge.
- `priority-property`: every ticket read includes an integer from 0 (none) to 4 (Low).
- `priority-writes`: create defaults to 0; edits keep omitted priority and 0 clears it.
- `priority-order`: a stage's indexed, paged work order keeps newest first within each level.
- `priority-guidance`: roles follow people's priorities without changing them autonomously.
- `priority-digest`: activity records numeric before/after values and digests name the levels.

## How to get to it (user POV)

Use `ticket_create` or `ticket_update` with `priority`: 1 Urgent, 2 High, 3 Medium,
4 Low, or 0 none. Read it with `ticket_get`. Use `ticket_list` with a `stage_id`
and `order: "priority"` to choose work in priority order.
The same fields work on the project's REST ticket endpoints. For the web picker
and card icons, see [Ticket priority](./factory-ticket-media.md#ticket-priority).
Open the Priority dropdown beside Stage and Assignee, or press P from the
selected card, the ticket panel (also narrow and expanded), or the page body.
Choose a named level, or press 0–4 while open; 0 clears priority. The current
level is checked. Escape closes without saving and returns focus to Priority.
Text fields and other open menus keep their keys. Pending writes disable the
dropdown, and refused writes show an inline error. Readers see the priority
badge; omitted and unknown values hide the control.

## Driving it with the repro environment

Preconditions: Factory is enabled for the deployment and project, the database
has the existing priority column and stage/priority index, and the caller has
Editor access for writes or Reader access for lists. Run `just dev` from this
checkout using the shared local database.

Create one ticket without priority, another with `priority: 1`, and another with
`priority: 4`. Read each with `ticket_get`: priorities are 0, 1 and 4. Edit the
Urgent ticket's title without priority and confirm it stays 1; set priority to 0
and confirm it clears. Values -1 and 5 are refused before a write.

List the stage with `order: "priority"` and `limit: 1`, following `next_cursor`
as `after` until it ends. The Low ticket precedes both tickets with no priority.
Default listing still uses newest first. A cursor from either order is refused
by the other. Omitting the stage or adding an owner filter is refused.

The existing journeys in tests/factory/test_ticket_journeys.py and
tests/server/test_factory_tools.py cover the public contracts;
tests/stores/test_ticket_filter_reads.py checks paging and bounded indexed SQL.

## Gotchas

Priority order requires one stage and cannot combine with owner, kind, needs or
completed_since filters. Each page is one statement with at most five bounded
index ranges and one bounded merge; priority 0 comes last. Within a priority,
newest creation time and then descending ID break ties. Cursors are opaque and
belong to their list order.

Agents choose higher-priority work first unless the project mandate, their role's
instructions or a person says otherwise. Agents change priorities only at a
person's request, including filing at the requester's stated priority. An agent's
priority-only update remains routine; a person's can wake the router.

Digest lines read, for example, `priority: none → Urgent`. The parser understands
both these lines and previously saved JSON digests. Keep the compatible-reader
floor and writer fencing in [the digest rollout guide](../docs/factory-digest-rollout.md)
when deploying or rolling back; priority introduces no private metadata format.
