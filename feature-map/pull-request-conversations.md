# Pull request conversations

Read, reply to and start GitHub review conversations beside the code in a pull
request's Changes subtab. Save local session comments alongside them and attach
them as context for the agent in chat. Top-level comments, commits and force pushes appear
together in Comments.

## Sub-features

- `request-selection`: A single PR opens its details directly; multiple PRs open
  a list with navigation back from details. The list header's
  **Filter pull requests by status** menu narrows it to Open, Draft, Merged or
  Closed with per-status counts; the choice survives opening a PR and returning.
  Its **Show fields** menu picks the Number, Repository and Status each row shows
  after the always-visible title, remembered per device across launches.
- `commit-history`: Comments interleave commit and force-push entries by time,
  with short commit links and exact timestamps on hover. Missing history is
  marked incomplete; the Comments badge counts only comments.
- `inline-threads`: Published conversations on old/new lines, both diff layouts,
  separate conversations at the same line and multiline range labels.
- `suggestions`: Fenced suggestions show referenced lines as removals and the
  replacement as additions, with syntax and word-level highlighting.
  Saved snippets are labeled as original context;
  unavailable ranges show the replacement without a comparison.
- `inline-reply`: Compact reply inputs expand on focus; Cancel collapses the
  composer and retains the draft. Markdown preview, account attribution and
  immediate posting remain available in the expanded composer.
- `new-conversation`: Gutter plus and line-selection actions for a single line or
  same-side range; independent conversations on lines with existing threads.
  Selection follows the drag, with the sidebar's theme tint and an accent gutter.
  The plus hides while the composer is open; its top-right X closes it.
  Cmd+Enter (Ctrl+Enter on Windows/Linux) performs the same action as **Submit**.
- `history`: On-demand pages, incomplete/error states, resolved collapse,
  unresolved navigation and original context for unplaceable conversations.
  Conversations on files hidden by the path filter are hidden with their file.
  Navigating to one clears the filter and shows **Filter cleared to show <file>**.
  Earlier local comments and outdated GitHub threads are hidden by default. Each
  file's overflow menu offers **Show earlier comments / Hide earlier comments**.
- `local-review`: Save session-only comments on either diff side, with pencil and
  trash actions in the comment header. Submitting an **Agent** comment attaches a context chip
  to the session composer while preserving existing text and attachments. Hover
  previews the comment; clicking reveals it in Changes with a border highlight
  that fades over three seconds. GitHub appears first in the destination selector;
  new comments use the browser's last explicit choice without changing open drafts.
  The full snapshots are sent only when the user submits their chat message.
  Sent comments show a file/line label and a Markdown preview in chat; IDs and
  revision coordinates are available under **Comment reference**.
  Feedback remains unread in the Inbox until its comment card is displayed;
  fetching it while loading or in a hidden file, revision or view does not mark it read.
- `file-controls`: The sidebar **Filter changed files** input (on narrow screens a
  toolbar button opens it above the list; hiding it clears the filter). Escape
  clears it, and **Clear filter** restores the list. Each file header has a
  **Copy path** button on desktop and an overflow menu with **Copy previous path**
  (renamed files) and **Open in** the provider, which is disabled with a reason when
  the head repository or revision is unknown.
- `thread-refresh`: Threads fetch separately and poll while Changes is open;
  other subtabs, the PR list and the collapsed rail stop requesting them.
  A compact **Loading review threads** spinner beside the layout toggle indicates
  an in-flight read. Conversation navigation shares the diff toolbar.
- `chat-references`: `#1234` and `owner/repo#12` in agent replies, user messages
  and /btw answers link to the PR. A bare `#1234` links only to a PR the session
  (or the side chat) links with that number, at its stored URL, on any host. It
  stays text when no linked PR has it, when linked PRs in two repos share it, and
  for providers where `#N` isn't a pull request (GitLab and Azure DevOps use `!N`).
  `owner/repo#12` links to github.com in a github.com checkout. `PR 1234` and
  `PRs 12 and 34` link each number to the session's linked PR with it, of any
  provider, or else to the one linked repo whose PR numbers it falls near (half
  the lowest to twice the highest), and stay text when two repos could be meant.
  All of them stay text in tool output, code, existing links and after an
  escaped `#`. Full PR URLs link as before. One written alone as inline code
  links too, with the chat's PR menu and opening preference but no status or card.
- `chat-link-menu`: With `pull_requests_v2`, right-click, Shift+F10 or the Menu
  key on a PR link in chat, a side chat included, opens a menu. It offers **Link
  to this session**, **Open in workspace sidebar** (where the sidebar shows PRs in
  their own tabs), **Open on GitHub**, **Copy GitHub link** and **Copy pull
  request number**, plus **Copy title** once the session's PR list, its overview
  or the link's card has read the PR and **Copy branch name** for the session's
  own PR. Link is greyed out with its reason when the session is full or its host
  can't check the link. Once the session links the PR, those who may change the
  session's PRs (its owner on a shared session) get **Remove from this session**
  in its place, last after a separator, host offline included; it's greyed out
  while another removal or a link of the PR is under way. Others still see Link,
  greyed out as already linked. While the
  link has keyboard focus, ⌘K offers the same actions. A side chat's link goes to the side
  chat's own session. A GitHub Enterprise link gets the menu only where the
  session already has a PR on that host. While its reply is still streaming in,
  a PR link stays as it was written: a click opens GitHub, and it has no menu,
  ⌘K actions, card, status or lookup. It gets them as the same element once the
  reply finishes, so a link focused meanwhile keeps its focus and ⌘K then acts
  on it.
- `chat-link-card`: With `pull_requests_v2`, where the session's host can look
  PRs up, a GitHub PR link in chat, a side chat's included, takes the PR's state
  color and icon once it's read, and hovering or focusing it opens a card with
  the PR's repository, number, title and state. The card's one action is the
  PR's other place: **Open on GitHub** when a click opens the sidebar, **Open in
  sidebar** when a click opens GitHub and the sidebar shows PRs in their own tabs,
  else none. Tab moves into it from the focused link. The session's own PR shows
  its state and card without a lookup when the app read its overview in the last
  five minutes; other PRs, including those only the session's stored list names,
  are looked up. A host that can't look PRs up keeps the link plain, with no card.
- `chat-link-click`: With `pull_requests_v2`, a plain click on a PR link in chat,
  tool output and side chats included, opens it where **Settings › General ›
  Links › Open pull requests in** says, per device: **Omnigent** shows it in its
  own tab of the sidebar on screen, **GitHub** opens its code host, and
  **Automatic** follows the server's `pull_request_open_in_omnigent` policy, which
  follows `pull_requests_v2`. ⌘K's setting row is the same choice. Where the
  sidebar doesn't show PRs in tabs, the click opens the code host. Shift, ⌘/Ctrl
  or Alt clicks and middle clicks open the link as before.
- `pr-page-link-click`: With `pull_requests_v2`, a plain click on a PR link in a
  pull request's description or comments, or on its `#N`, follows the same
  setting. In a sidebar that shows PRs in tabs, **Omnigent** opens the linked PR
  in a tab of its own, or selects the tab already showing it. A link to a PR's
  Files or Commits shows that section, in that PR's tab too. The link says so
  in its title and accessible description. Its hover card offers the other place:
  **Open on GitHub**, or **Open in sidebar** while GitHub is chosen. Elsewhere,
  and with Shift, ⌘/Ctrl, Alt or middle clicks, the link opens its code host as
  before.
- `comment-time-link`: A comment's time ("2h ago") links to the comment on its
  code host, in Activity, the side panel and review threads. A plain click or
  ⌘/Ctrl-click opens it like the comment's **Open in browser**. Right-click
  opens the browser's own menu, whose **Copy Link Address** copies the link,
  and Shift or middle clicks keep the browser's own handling. A
  comment with no link of its own, such as a review's body, shows plain text.
- `sidebar-flyout-link-click`: With `pull_requests_v2`, a plain click on the PR
  number in a sidebar row's hover card follows the same setting for the session
  on screen, even when its chat shows no PR link or its host is offline. Another
  row's PR opens its code host, without switching sessions.
- `render-recovery`: A panel render failure shows **Try again** while chat,
  Workspace tabs and mobile Close remain usable.

## How to get to it (user POV)

- `rail`: Open a session, expand Workspace, choose Pull Requests, then open Changes.
- `composer-desktop`: Click the desktop composer's PR link, then open Changes.
- `tabs-sidebar`: With `workspace_sidebar_v2` on, in a desktop app or desktop
  browser (not a touch client), open a session and choose **New tab → Pull
  Requests** in the workspace sidebar; in a window narrower than 1181px, choose
  Pull Requests from the session-actions menu, which opens the Workspace drawer.
  The list shows even when the session has one pull request; select one to open
  it in that tab, then open Changes. The desktop composer's PR link opens a
  session's only pull request in its own tab. ⌘K → **Show all pull requests**
  selects the session's Pull Requests tab, or opens one, and shows a collapsed
  workspace sidebar. A pull request's page has an **All pull requests** button
  that does the same and leaves the pull request's own tab open.
- `session-mobile`: Open the session-actions menu, choose Pull Requests, then open Changes in the drawer.
- `canvas`: Open a conversation beside Canvas, click its composer PR link,
  then open Changes.

A session with one PR opens its details directly. With multiple PRs, select a
request from the list first; **All pull requests** returns to that list.
Choose Comments on any of these surfaces to see commit history.

With a pointer, hovering the composer's PR link previews each PR's status. The
icon beside each title opens that PR in a new browser tab without opening the
panel. `tests/e2e_ui/github/test_composer_pr_status.py` covers the preview,
its links and the touch and keyboard paths.

- `chat-transcript`: In a session whose checkout is on github.com, an agent reply,
  your own message, a side chat or a /btw answer that mentions a PR reference.

On each surface, **Try again** retries failed panel content. Switching sessions
also clears a failed panel. Healthy chat drafts stay mounted; content inside a
failed panel is recreated on recovery.

## Driving it with the repro environment

Preconditions: Build this checkout and launch the isolated instance with
[Verify Omnigent](skills/verify-omnigent/SKILL.md). No live GitHub credentials
are needed for the browser journeys; their PR responses are stubbed.

`tests/e2e_ui/github/test_github_tab.py::test_github_tab_shows_summary_checks_and_file_tree`
covers single-PR details through `rail` and `canvas`.
`tests/e2e_ui/github/test_github_tab.py::test_composer_pr_link_opens_github_tab`
covers single and multiple PRs through the desktop and mobile composers.
`tests/e2e_ui/github/test_session_pr_selection.py::test_session_pr_selection_and_unlink`
covers linking and unlinking across multiple, single and empty PR states.
Row fields have component coverage in `web/src/shell/PullRequestPanel.test.tsx`
(`row fields`). Manually, link PRs from a long non-github.com host such as
`git.example.com`: each row shows its title first. Under **Show fields**, turn on
Repository and turn off Status, relaunch the app and confirm the rows keep that
choice, while hovering a row still shows its full identity and title.

Run `tests/e2e_ui/github/test_github_tab.py::test_reply_to_inline_review_conversation`
through the instance with recording enabled. Its four variants cover `rail`,
`composer-desktop`, `composer-mobile` and `canvas`: a conversation renders inside
the real diff, its draft survives the PR list, tabs and layout switching, preview
renders Markdown, and exactly one reply remains after refresh. Each variant also
creates a separate conversation on an occupied new-side line and a range on the
old side, verifying coordinates, placement and deduplication after refresh.
It checks focus-to-expand, Cancel and keyboard reopening, collapse after posting,
and the gutter plus centered over the line-number/code divider in both layouts.
Suggestion assertions verify the before/after lines and numbers, highlighting, mobile sizing,
and original-context labeling on outdated threads after **Show earlier comments**
is selected in the file's overflow menu. Component tests cover empty
replacements, ordinary Markdown/code and unavailable context; mapping tests
cover side/range selection, partial patches and historical coordinates.

The existing
`tests/e2e_ui/github/test_github_tab.py::test_post_top_level_pr_comment`
covers the separate Comments composer and interleaved commit/force-push history
through `rail`, `composer-mobile` and `canvas`; on desktop the composer link
opens the same panel as `rail`. Component and runner tests carry the
pagination, old-side placement, revision, permission and failure matrices.

Render recovery has component coverage in
`web/src/components/RenderErrorBoundary.test.tsx` and
`web/src/shell/AppShell.pullRequestTabVisibility.test.tsx`. Manually inject a
render exception in the panel and open it through each entry above. Confirm
chat, Workspace tabs or mobile Close still work; clear the fault and choose
**Try again**. Also navigate to another session and confirm recovery.

For local review, use any of the four entry points above, select a diff line,
choose **Agent**, and submit comments on two files. Confirm two context chips
appear beside the existing chat draft without changing its text or attachments.
Hover each chip to preview the body and click it to reveal the comment in
Changes with a brief border highlight. Open another comment and confirm the
destination choice is remembered, including after a reload. Send the chat message
and confirm both comment snapshots reach the agent. In the sent message, check
that formatting in each comment is preserved and **Comment reference** expands
to show its ID and revision coordinates. Switch PRs and sessions to
check isolation. After a new commit, verify
earlier comments retain their old line references. Repeat in split and unified
layouts and on mobile.

The four browser variants also save local comments on both diff sides,
cross-check session storage through the REST API, attach both comments to
an existing chat draft, and reveal a comment from its chip. Provider write
counts remain unchanged. Component tests cover send serialization, edits,
removal, session isolation and draft persistence across reloads.

For a live check, use a disposable GitHub PR with current, old-side, resolved
and outdated threads. Open Changes, compare both layouts to GitHub, focus the
reply input and type a draft. Cancel, reopen and confirm the text survives.
Preview the reply, switch tabs and back, post, then refresh. Confirm one reply
under the displayed account on GitHub. Move the commented line in a new commit
and confirm the discussion remains accessible. Click a line number and its plus
to start another conversation; drag line numbers or Shift-click to select a range
and click its gutter plus. Confirm the range on GitHub. In browser Network, the existing
thread requests should poll only while Changes is visible.
For an existing comment with a fenced `suggestion`, compare its red removal and
green addition rows to GitHub, including a multiline replacement. Expand an
outdated thread and confirm the suggestion uses its labeled original context.

Chat references have component coverage in
`web/src/components/blocks/ChatMarkdown.prRefs.test.tsx`,
`web/src/pages/ChatPage.userBubble.test.tsx` and
`web/src/components/ai-elements/pullRequestRefs.test.ts`; the runner's workspace
repo choice is in `tests/runner/test_pr_resource.py`. Manually, in a github.com
checkout, send `See #4242 and acme/lib#7` and have the agent repeat it; both link
to github.com when the session links #4242. A number the session doesn't link
stays text. With #4242 linked, have the agent write "PR 4243": it links to pull
4243 in #4242's repo by number range. Repeat in a side chat and through /btw.

`chat-link-menu`: `web/src/shell/pullRequestLinks/ChatPullRequestLinkMenu.test.tsx`
covers the items, reasons, linking, side chats, Enterprise hosts, ⌘K and the
title and branch it can copy, and
`tests/e2e_ui/github/test_new_pull_request_page.py::test_a_chat_pull_request_link_opens_its_menu`
right-clicks an agent's PR link, opens the menu again with Shift+F10, and opens
the PR in the workspace sidebar. Manually, with `pull_requests_v2` on, right-click
a PR link in an agent reply and choose **Link to this session**; a toast confirms
it and the Pull Requests tab shows the PR.

`chat-link-card`: `web/src/shell/pullRequestReferences/ChatPullRequestReferenceScope.test.tsx`
covers the read through the session's host, side chats, session switches, the flag, a
host that can't look PRs up, the card's action, a PR the session already knows and a
link whose reply is still streaming, `web/src/lib/pullRequestReferences/sessionLookups.test.ts`
covers those seeds, and
`tests/e2e_ui/github/test_new_pull_request_page.py::test_a_chat_pull_request_link_shows_its_hover_card`
hovers an agent's PR link on a real host, checks the card and its Open on GitHub action,
and checks a PR link in a table keeps its column. Manually, with
`pull_requests_v2` on, hover a PR link in an agent reply: the card shows the PR's title
and state.

`chat-link-click`: `web/src/shell/pullRequestReferences/ChatPullRequestReferenceScope.test.tsx`
covers the click before and after the PR's status arrives, side chats, tool output,
modified and middle clicks, each choice against each policy, and a sidebar without PR
tabs; `web/src/lib/pullRequestOpenDestination.test.ts` covers how the choice resolves,
`web/src/shell/pullRequestLinks/pullRequestLinkOpening.test.ts` covers the command a click
runs and the card's other place, and
`tests/e2e_ui/github/test_new_pull_request_page.py::test_a_plain_click_on_a_chat_pull_request_link_shows_it_in_the_sidebar`
clicks an agent's PR link, checks the PR opens in the sidebar without a new window,
then chooses GitHub, checks the same click opens a new window, and opens the sidebar
from the card instead. Manually, with `pull_requests_v2` on, click a PR link in an
agent reply.

`pr-page-link-click`: `web/src/shell/pullRequestLinks/usePullRequestPageLinkBehavior.test.tsx`
covers description links and `#N`, the hint before and after the PR's status arrives,
GitHub chosen with the card's sidebar action, Automatic's policy, modified and middle
clicks, a sidebar without PR tabs and the flag off.
`web/src/shell/pullRequestLinks/pullRequestLinkOpening.test.ts` covers how a click
resolves, and `web/src/shell/workspaceTabs/workspaceTabsSessions.test.ts` covers a
section link reaching a PR's tab that is already open, the selected one included. `tests/e2e_ui/github/test_new_pull_request_page.py::test_a_link_to_another_pr_in_a_description_opens_it_in_its_own_tab`
opens a PR whose description links another, clicks the link and checks the other PR
opens in a new tab with no new window. It then clicks the link again from the first
PR's tab and checks the same tab is selected. Manually, with `pull_requests_v2` on, open a PR
whose description links another PR and click that link.

## Gotchas

- A bare chat reference follows the session's linked PRs, not the workspace's
  repo, so a `#N` the agent mentions without linking its PR stays text. A
  `PR N` may still link by number range, so a year-like `PR 2024` can link
  when the session only links PRs in the low thousands.
  `owner/repo#N` links only to github.com.

- Browser stubs prove UI behavior; runner/host tests prove provider transport.
  They do not constitute a live GitHub write test.
- GitHub exposes commit times, not regular push times. Commit rows use commit
  time; force-push rows use the event time. The latest 100 activity entries are
  loaded; an incomplete-history link opens the full GitHub timeline.
  Timeline-only reads may be cached for 30 seconds; comments still refresh normally.
- Session file comments addressed to the agent and PR top-level comments are
  separate features. Review replies publish immediately, without a draft review.
- Local review comments reuse session comment storage, with immutable PR
  coordinates in `anchor_metadata` separate from Files character offsets. They
  persist across reloads and are never posted to GitHub. Only explicitly attached
  comments enter the chat message; Files comments are not included automatically.
  Chips persist with the session draft; removing one deletes the saved comment.
- Older history refreshes on demand; a first-page poll does not refresh every page.
- Hidden-context and outdated conversations use an explicit original snippet;
  they are never attached to an unrelated current line.
- Canvas requires its release feature. Mobile uses the drawer instead of Workspace.
- Unsubmitted inline comment drafts survive navigation but not a browser reload.
- New ranges must stay within one displayed diff hunk and on one side. A changed
  base/head revision preserves the draft but requires selecting its lines again.
- New conversations publish immediately as a submitted comment review. They do
  not append to an existing thread or submit an existing pending review.
- Suggestion diffs reuse loaded patches and saved snippets; applying a suggestion
  is not supported.
