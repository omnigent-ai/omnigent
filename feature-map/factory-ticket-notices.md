# Factory ticket delivery notices

When a ticket message cannot reach a named role, the ticket and the router's
next activity digest can show the same short explanation.

## Sub-features

- `missed-role` shows a System line for a confirmed miss to a mentioned role or the Reviewer.
- `router-digest` includes that line in the usual background digest.
- `priority-digest` names priority changes, for example `priority: none → Urgent`
  (then High, Medium, Low, or none), with the same meaning in chat cards.
  See [ticket priority](./factory-ticket-priority.md).
- `expired-role` shows a System line when an event expires before reaching a role it named.
- `hourly-limit` allows one line per ticket, role and reason in each UTC hour.
- A session prompt waiting 30 minutes sends the project's router one notice per continuous wait; after all prompts are answered, a new prompt starts a new wait.

## How to get to it (user POV)

Open a ticket from the Factory board or its direct link and read its activity.
Open the project's router session (usually Lead) to see the same line in the
next ticket digest. An agent can read the ticket's activity with `ticket_events`.

## Driving it with the repro environment

Preconditions: Enable `factory,factory_digest_writes,factory_undelivered_notices`
in the server's `OMNIGENT_FEATURES`. Enable Factory on the project, start its
router and leave a role named QA without a session. The notices flag defaults
off even with Factory enabled.

For prompt-wait notices, the database must include `pending_elicitation_since`.
Enable `factory` for the project owner and on the project, with its Lead set up
and its selected router running. Keep `factory_digest_writes` enabled (it follows
`factory` by default), the Factory background gate open, and the notifier running.
If the notifier's `interval_scale` or `scan_interval` settings are supplied, neither
may be negative. Beta storage must be ready for scans that use a database lease.
Prompt notices do not require `factory_undelivered_notices` or
`factory_agent_role_mentions`, and work with project reliability reminders disabled.

1. Comment `@QA please review` on an active ticket. The router can accept the
   fallback. Check the ticket for `Not delivered to QA: no available session`.
2. Repeat in the same hour. Reload the ticket or read its activity as an agent.
   Both comments remain visible with one System line. Check the router's next
   digest for that line. The fallback turns arrive separately.
3. Disable `factory_undelivered_notices` and repeat on a new ticket. There is
   no System line. See `tests/factory/test_notifications.py::test_missed_role_notice_reaches_router_once_per_hour`.
4. With no router session, comment `@QA please review` and wait out the
   24-hour pending window. The ticket shows `Not delivered to QA: notification
   expired`. See `test_expiry_names_the_mentioned_role_within_its_sql_budget`.
5. Open a prompt in a project session and leave it unanswered for 30 minutes.
   After the next board scan, check the router for one `Session … has been waiting
   on a prompt since …` notice; overlapping prompts and scanner restarts must not
   repeat it. Answer all prompts, then open another: it starts a new 30-minute
   wait, including if the answers arrived while Factory was off. The clock-driven
   `tests/factory/test_board_scan.py::test_prompt_period_notice_uses_durable_input_identity`
   verifies the two notices without a real wait; the off/on sequence is covered by
   `tests/stores/test_conversation_store.py::test_pending_period_starts_fresh_after_factory_off_zero_and_reenable`.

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
delivery. Ordinary expiry posts those saved misses first, then an "expired"
line for each role the event named that never got it: an @mentioned role, or
the first Reviewer for a move into review. Both share the three-line cap.
The deadline check runs before planning, so expiry doesn't name a role that
only planning would find, such as the assignee a person's comment goes to or
the Reviewer of an agent's comment in review. A removed role, or one
mentioned by a name it no longer has, gets no line. Expiry reads only the
project's first page of 100 roles, so a role past it, even a configured
Reviewer, gets no line. Expiry compares the roles' current sessions with the
sessions that saved or wrote the event, so a role whose session refused it,
or one reassigned since delivery, can still be named. A role that can't be
read still lets its event's saved misses post. A second event that expires
in the same UTC hour for the same ticket and role shares the first one's
line. Expiry without a project, digest import expiry, digest expiry and
expired handoff recovery post no "expired" line; naming the role in recovery
would need a planning read under the row lock.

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
