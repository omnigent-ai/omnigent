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

Notices stop when 100 ordinary activity positions remain, leaving room for
comments and other ticket activity. Stage moves have a separate reserve.

A pending retry or an uncertain delivery alone produces no notice. Enable
notices only after all replicas can restore a saved claim. An older replica
can settle the event without posting its notices.

Misses are saved when the notifier reserves a route or claims an optional
delivery. Expiry posts only those saved misses. No expiry posts an
"expired" line for the role the event waited on, because the deadline check
runs before planning and `decision.role_id` is unset. A mentioned role with
no session and no router never reaches a reserve, so its miss isn't saved
and the event expires silently.

Expired worker-handoff recovery, unopened expiry, legacy digest imports,
digest expiry and digest access loss can bypass notices. If the primary
stays pending, the notifier loses misses discovered after the optional
claim, including a session without a host (`no_host`), a relay limit or
expiry. Later passes skip the claimed delivery.

If the notice append fails after settlement, the notifier logs the failure
and does not retry it. Silence does not guarantee receipt. Two misses across
a UTC hour boundary can produce two lines just seconds apart.
