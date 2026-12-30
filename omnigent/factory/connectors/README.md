# Observable provider events

These parsers consume authorized response bodies. They perform no requests or
writes. The future transport must verify tenant and source bindings, request
all needed fields, and pass denied responses as errors rather than empty lists.
A successful empty page means the authorized scope contains no visible items.
Capabilities describe readable evidence, not a guarantee of unlimited retention.

Jira issue creation uses the issue's creation time. Assignment events use the
changelog history id and time, including repeated assignments to the same account.
Search pages use nextPageToken or an offset. Expanded changelogs must be complete;
truncation reports a gap and blocks checkpoint advancement. Search by creation
alone cannot discover assignment changes on older issues: the transport must
search by update time and fully enumerate each returned changelog.

Linear creation uses createdAt and immutable issue and team ids. Request nodes
and pageInfo, and follow endCursor while hasNextPage is true. Issue renames do not
change identity. Only visible, retained issues can be observed.

GitHub creation uses created_at. Skip PRs in the issues feed; the pulls feed carries
them under the same repository-local number, which is the item's identity (the
number the item read takes). Read each pull's issue events or timeline. Pass history
keyed by the pull's number. Review request history uses event id and created_at;
every re-request is distinct. Missing per-pull history reports a coverage gap;
an explicit empty history means no requests. Outstanding requested_reviewers
and requested_teams form a separate
snapshot capability with unknown occurrence time; it cannot detect re-requests.
Repository names are not source identities; the repository's numeric id is. The caller
must verify the repository's numeric id before binding feeds, follow REST Link
pagination for every feed and every per-pull event page, and checkpoint the
combined page only when all constituent feeds have been accepted.

PagerDuty creation uses created_at and incident id. Request all statuses,
including resolved incidents, for selected service ids within an explicit since
and until interval. Follow offset and limit while more is true. Additional
alerts, acknowledgments and resolutions do not create occurrences. The visible
window is bounded by provider incident retention and authorized services.

For every provider, use overlapping time windows to handle delayed indexing and
deduplicate by SourceOccurrence.identity in durable storage. No finite overlap
proves complete history. Report known delayed indexing with interrupted_page,
retry the same checkpoint, and report expired cursors as coverage gaps requiring
explicit recovery. Provider retention, deletion and permission changes can limit
history; do not silently advance across a known gap. Rate limits require waiting
for the provider's retry/reset guidance outside this package and retrying the
same cursor. These parsers never sleep or retry requests. Use interrupted_page
for rate limits, not a successful empty page.

Call matching_occurrences with a WatchSpec and parsed occurrences. Filters are
exact stable ids, and all filters must match. WatchSpec rejects a filter
that any selected event does not support:

- Jira issue_created, Linear issue_created and PagerDuty incident_created: none.
- Jira assignee_changed: assignee_id, the historical target assignee rather than
  the issue's current assignee.
- GitHub issue_opened and pr_opened: author_id.
- GitHub review_requested and review_requested_outstanding: reviewer_id.

Creation events have no status, assignee or label filters because poll-time state
cannot establish creation-time state. Source selection remains available.
Resolve account-relative choices at setup. Deduplicate with unseen_occurrences
against accepted identities; persist new identities and page effects atomically.
Only then call confirmed_cursor with durably_accepted=True. The caller owns
checkpoint persistence and must retain the previous checkpoint on retries or gaps.
An accepted final page returns CheckpointState.COMPLETE, distinct from an absent
checkpoint. Every occurrence identity uses provider, provider instance, immutable
item id, event and occurrence id. GitHub's identity also carries the repository id
because its numbers are only unique per repository. Source ids remain available
for scope matching;
moving an item does not repeat its creation or historical occurrences. Reviewer filter values
use user:<id> or team:<id> to keep the two namespaces distinct.
HTTP 429 responses and GraphQL RATELIMITED errors in a 2xx response return a
rate_limited retry result.
Only explicit forbidden or not-found GraphQL codes are scope denials; transient
server errors return retry results and other failures raise ProviderResponseError.

The transport passes response headers and the GitHub error body so throttling
is not mistaken for revoked access.
