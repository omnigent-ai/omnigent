# Factory ticket delivery notices

When a ticket message cannot reach a named role, the ticket and the router's
next activity digest can show the same short explanation.

## Sub-features

- `missed-role` shows a System line for a confirmed miss to a mentioned role or the Reviewer.
- `router-digest` includes that line in the usual background digest.
- `hourly-limit` allows one line per ticket, role and reason in each UTC hour.

## How to get to it (user POV)

Open a ticket from the Factory board or its direct link and read its activity.
Open the project's router session (usually Lead) to see the same line in the
next ticket digest. An agent can read the ticket's activity with `ticket_events`.

## Driving it with the repro environment

Preconditions: Enable `factory,factory_digest_writes,factory_undelivered_notices`
in the server's `OMNIGENT_FEATURES`. Enable Factory on the project, start its
router and leave a role named QA without a session. The notices flag defaults
off even with Factory enabled.

1. Comment `@QA please review` on an active ticket. The router can accept the
   fallback. Check the ticket for `Not delivered to QA: no available session`.
2. Repeat in the same hour. Reload the ticket or read its activity as an agent.
   Both comments remain visible with one System line. Check the router's next
   digest for that line. The fallback turns arrive separately.
3. Disable `factory_undelivered_notices` and repeat on a new ticket. There is
   no System line. See `tests/factory/test_notifications.py::test_missed_role_notice_reaches_router_once_per_hour`.

## Gotchas

A comment can produce up to three notices in mention order. A Reviewer
blocked by the relay limit gets one of those slots even if the comment
doesn't name the Reviewer. A same-hour duplicate still uses a slot.

A pending retry or an uncertain delivery alone produces no notice. A miss
known at claim time can appear when another server completes the delivery.
Events that expire before they can be opened, legacy digest imports, and
digests that expire or lose access produce no notice. Silence does not
guarantee receipt. Two misses across a UTC hour boundary can produce two
lines just seconds apart.
