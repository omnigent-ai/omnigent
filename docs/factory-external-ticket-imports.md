# Import Factory tickets by external reference

With Factory enabled for the project, an Editor can create a ticket once per
source item. Reuse the same `external_ref` and create body when retrying a failed
or uncertain request. No source-system credentials or requester override are
accepted by this API.

```http
POST /v1/projects/<project_id>/tickets
Content-Type: application/json

{"title":"Repair the import job","external_ref":{"provider":"gitlab","host":"gitlab.example.com","project":"12345","item":"issue:42"}}
```

The first successful request creates a ticket. An identical repeat returns the
same ticket with HTTP 200, including any later local edits. It records no second
creation activity or notification. The same reference with different create
intent returns HTTP 409 naming the existing ticket; explicitly update that
ticket through the normal edit API if an update is wanted. A reference cannot be
edited or transferred. Attribution remains the authenticated caller's identity.

A Viewer can recover the ticket without recreating it:

```http
POST /v1/projects/<project_id>/tickets:lookup-external-ref
Content-Type: application/json

{"external_ref":{"provider":"gitlab","host":"gitlab.example.com","project":"12345","item":"issue:42"}}
```

Lookup and single-ticket GET include `external_ref` for imported tickets. Ticket
lists and creation responses omit it. Inaccessible projects and absent references
return 404. Creation still requires Editor, even when its result already exists.
A missing initial import event returns 503 on create or lookup: retry after the
temporary storage unavailability is resolved. If it persists, the ticket's import
record may be damaged. References stay reserved while their tickets exist,
including completed tickets. The authorized `POST /v1/projects/<project_id>/tickets:delete-all`
bulk cleanup releases references when it removes their tickets. Reimporting one
then creates a fresh ticket with the same deterministic ID and a new incarnation;
it inherits no old read markers, session links or attachment events.

## Identity and retry rules

`external_ref` is an optional object containing exactly four strict strings:

- `provider`: 1–32 ASCII characters matching `[a-z][a-z0-9_-]*`, normalized to
  lowercase.
- `host`: a DNS authority, normalized to lowercase, with an optional port from
  1 to 65535. One final DNS root dot is removed; a port is normalized to decimal.
  Explicit ports stay explicit, including 443. The DNS name is at most 253 ASCII
  characters, each label at most 63, and the complete authority at most 259.
  Supply international names as IDNA labels. Schemes, credentials, URL paths,
  queries, fragments and IP literals are rejected.
- `project`: an opaque source project identity, at most 256 UTF-8 bytes. Case and
  Unicode bytes are preserved. Nested groups are allowed; leading/trailing
  slashes, empty or dot path segments, controls and surrounding whitespace are
  rejected. Prefer immutable provider IDs, such as GitLab's numeric project ID,
  so repository moves or renames do not change the reference.
- `item`: an opaque source item identity, at most 128 UTF-8 bytes. Include its
  kind where necessary, such as `issue:42`. Case and bytes are preserved. Slashes,
  controls and surrounding whitespace are rejected.

The canonical compact UTF-8 JSON array `[1,provider,host,project,item]` must fit
768 bytes, including JSON escaping. There is no URL decoding, Unicode
normalization, provider API lookup, or alias inference. A project path and its
numeric ID, or `42` and `issue:42`, are different identities. References are
unique within the current workspace and Factory project. Do not include secrets;
an agent reference that matches the secret scanner is rejected, never redacted
into a different identity.

Retry comparison preserves the original create intent, independent of mutable
ticket state. It trims the title and label keys, compares label sets and related
ID sets independently of order, and treats omitted/default fields equally.
Description and label values retain their exact bytes. An omitted stage means
"use the initial stage when first created" even if project settings later change.
The authenticated requester and whether the caller is an agent are part of the
intent; restarting an agent session does not change it. Importers should retain
the original create body rather than rebuild it from the ticket's current fields.

## Storage and compatible readers

There is no schema change. An imported ticket's ID is the first 16 bytes of
SHA-256 over the compact JSON scope
`["factory.external-ticket.v1",workspace_id,project_id]` followed by its canonical
reference array. Ordinary tickets keep their random IDs. The full reference and
a versioned original-create fingerprint live in the encrypted initial event,
whose event ID equals the ticket ID. Full-reference comparison rejects hash
collisions; a matching ID alone never establishes a successful retry.

Each newly created import also stores a random incarnation in that private event
metadata. Read markers and live history caches distinguish incarnations, so
same-second deletion and recreation cannot reuse the previous ticket's read state
or cached activity. This does not change ordinary tickets or their read markers.

Compaction retains up to 1,000 overflow read markers per user and project in one
private preference row, evicting the oldest overflow entries first. These rows
contain only ticket IDs, incarnations, read positions and format/pruning metadata,
never ticket text. They can outlive ticket or project deletion. Later reads of
that project's pages lazily remove deleted or replaced incarnations in bounded
pages; account deletion removes the user's preferences. After the overflow cap is
reached, an evicted imported ticket can show unread until it is read again.

Frozen notification batches settle the members they still own, even if bulk
cleanup deletes another member. Older manifests without incarnation metadata are
recovered from their surviving creation events without changing their delivery
input IDs. Frozen real incarnations distinguish notifications for same-second
reimports. Rolling back to a pre-PR server while an import batch is pending may
deliver that batch once more; ordinary batches keep their existing identity.
A stale pending scan cannot reopen an event that another worker has already settled.

Scoped deterministic IDs permit someone with raw database access to test guesses
about a ticket's source identity. They do not expose the reference through
unauthorized APIs. The existing event content envelope protects reference and
fingerprint storage when encryption is configured.

Deploy readers that filter the private `external_ref_create` activity payload key
to every instance sharing the database before starting import traffic. Older
readers do not know to hide that metadata. After imports exist, retain that reader
filter when rolling back application writers. Do not delete the metadata to
roll back: it is the durable evidence needed for correct lookup and retries.
