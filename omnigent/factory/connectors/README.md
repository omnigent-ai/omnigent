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

GitHub creation uses created_at. Check whether each PR in the issues feed has
a pull representation with the same repository-local number, then keep the
immutable pull id for PR identity. Missing pull representations report a gap. Read each pull's issue events or timeline. Pass history keyed by
the pull's numeric id. Review request history uses event id and created_at;
every re-request is distinct. Missing per-pull history reports a coverage gap;
an explicit empty history means no requests. Outstanding requested_reviewers
and requested_teams form a separate
snapshot capability with unknown occurrence time; it cannot detect re-requests.
Repository names and issue numbers are not source or item identities. The caller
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
exact values: account ids are stable ids, while status and label values are
provider text or ids as supplied in attributes. All filters must match. Creation
events reject status, assignee and label filters because poll-time state cannot
establish creation-time state. Source selection remains available. Assignment-change
filters use the historical target assignee, not the issue's current assignee.
Resolve account-relative choices at setup. Deduplicate with unseen_occurrences
against accepted identities; persist new identities and page effects atomically.
Only then call confirmed_cursor with durably_accepted=True. The caller owns
checkpoint persistence and must retain the previous checkpoint on retries or gaps.
An accepted final page returns CheckpointState.COMPLETE, distinct from an absent
checkpoint. Every occurrence identity uses provider, provider instance, immutable
item id, event and occurrence id. Source ids remain available for scope matching;
moving an item does not repeat its creation or historical occurrences. Reviewer filter values
use user:<id> or team:<id> to keep the two namespaces distinct.
HTTP 429 and GraphQL RATELIMITED responses return a rate_limited retry result.
Only explicit forbidden or not-found GraphQL codes are scope denials; transient
server errors return retry results and other failures raise ProviderResponseError.

The transport passes response headers and the GitHub error body so throttling
is not mistaken for revoked access.
