# Factory ticket delivery notices

When a ticket message cannot reach a named role, the ticket and the router's
next activity digest can show the same short explanation.

## Sub-features

- `missed-role` shows a System line for a confirmed miss to a mentioned role or the Reviewer.
- `router-digest` includes that line in the usual background digest.
- `priority-digest` names priority changes, for example `priority: none → Urgent`
  (then High, Medium, Low, or none), with the same meaning in chat cards.
  See [ticket priority](./factory-ticket-priority.md).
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
`factory_undelivered_notices` only after every follower and leader runs this
code; an older replica can settle an event without posting its notices.

Misses are saved when the notifier reserves a route or claims an optional
delivery. Expiry posts only those saved misses. No expiry posts an
"expired" line for the role the event waited on, because the deadline check
runs before planning and `decision.role_id` is unset. A mentioned role with
no session and no router never reaches a reserve, so its miss isn't saved
and the event expires silently.

Changed handoff recovery posts its saved misses after commit. Unopened
expiry and legacy digest imports can bypass notices. The three digest
settlements (expiry, author access loss and the router's own digest) post
nothing: saved metadata cannot distinguish an unattempted notice from a
failed append, so publishing would retry failures or replay across UTC hours.
If the primary stays pending, the notifier loses misses discovered after
the optional claim, including a session without a host (`no_host`), a relay limit or
expiry. Later passes skip the claimed delivery.

After an outage, one pass can append up to 8 pages × 32 events × 3 lines =
768 lines, considering each recovered event once (`PAGES_PER_PASS` and
`AGENT_MENTION_LIMIT` in `omnigent/factory/notifications.py`, `OUTBOX_PAGE_MAX`
in `omnigent/factory/ticket_store.py`).

If the notice append fails after settlement, the notifier logs each failed
line once and does not retry it. A crash between commit and append loses
that line. Silence does not guarantee receipt. Two misses across
a UTC hour boundary can produce two lines just seconds apart.
