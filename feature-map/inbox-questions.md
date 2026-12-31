# Inbox questions and replies

An agent can leave a question in its owner's Inbox and end its turn. The answer, given
minutes or days later, reaches the session as its next message, even if the session's
host was away. Any other item a session posted takes a reply the same way.

## Sub-features

- `question-card`: up to three questions with options, the agent's recommendation first,
  or an answer in the viewer's own words. An unsent answer survives leaving the page.
- `question-answer`: the card closes once the server has the answer; the session's next
  message repeats each question with its answer.
- `question-saved`: with the session's host away, the answer is saved and sent when it
  connects.
- `question-dismissed`: Dismiss closes the card and tells the session not to ask again.
- `question-refused`: an archived, closed or unreachable session leaves the card open
  with the reason; Dismiss still closes it.
- `item-reply`: Reply on a follow-up, reminder or notice sends the viewer's words and
  closes the item. Omni Advisor's items have no reply.
- `question-count`: a question counts in the Inbox badge until it is answered, read or not.
- `question-in-session`: a question also waits above the session's message box, folded to
  its title. Answering it there or in the Inbox clears both.
- `question-mark`: a session with an open question shows **Needs response** in the sidebar
  and on its project's board, and sorts under **Needs attention**.
- `question-notification`: a new question raises a desktop notification that opens the
  Inbox, unless its session is muted or the question is already on screen.

## How to get to it (user POV)

- Inbox → **All** or **Awaiting response** → a card marked **Question**. The newest one is
  open. Choose with a click or the number keys, page with **Prev** and **Next**, then
  **Submit** or press Enter.
- Inbox → any other card a session posted → **Reply** → type → **Send**, or Cmd/Ctrl+Enter.
- The session itself → the question's title above the message box → the same form.
- In the session: the answer is the user's own message, starting `[Answer to your Inbox
  question …]` or `[Reply to your Inbox item …]`.

## Driving it with the repro environment

Preconditions: the server runs with `OMNIGENT_FEATURES=inbox_decisions`, and the session's
agent keeps the `user_inbox` tool group. Script the model to call `sys_user_inbox_ask`.

- Ask, answer with the host stopped, restart the server, start the host:
  tests/e2e/test_inbox_decision_e2e.py.
- Card, own words, refusal, Dismiss and Reply: web/src/pages/InboxPage.test.tsx.
- The strip above the message box and the notification:
  web/src/components/inbox/SessionQuestions.test.tsx.
- Agents, other users, archived sessions and a repeated answer:
  tests/server/routes/test_inbox_items_routes.py.

## Gotchas

- A question a tool call waits on, such as Claude Code's own, is an **approval** card. It
  lives in memory and holds its turn open; a **Question** card does neither.
- **Mark all as read** leaves questions open.
- The mark comes from the viewer's own Inbox, so a person the session is shared with does
  not see it.
- Turning the flag off stops new questions and replies. One already asked can be answered.
- A runner offers the tool to agents it loads after the flag turns on.
