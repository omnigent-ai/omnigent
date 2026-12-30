// What Brief me puts in a composer. The viewer can edit it, and nothing is sent until they do.
export const OVERVIEW_BRIEF_REQUEST = `Brief me on all of my sessions so I can catch up quickly.

Call sys_session_list with needs_user: true to see what is waiting on me, then once without it for everything else. Open a session's history only when its row doesn't explain itself. Link each session as [title](/c/<session id>).

1. Needs me, longest wait first: what the work is for, what it asks, what each option leads to, and which one you would pick and why.
2. Failed: the error, and whether a retry is worth it.
3. Finished: the result and its pull request, when the last items show the work is done.
4. Quiet: running with no activity for over two hours, or idle with work left. Check before calling it stuck.
5. Overlaps: sessions doing the same work.

Give only counts for the rest, and count an automation's repeated runs as one. Keep it under 40 lines, and say what you could not check. Don't answer, approve, message or archive anything until I tell you to.`;
