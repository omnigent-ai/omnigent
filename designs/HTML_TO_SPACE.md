# HTML Files as Local Space Drafts

Any HTML file — in a session workspace, a project document, or on local disk — can be previewed directly as a local draft and promoted to a Space when server-side persistence, a hosted URL, or sharing ACLs are needed.

## Motivation

Models are effective at authoring standalone HTML files, and many artifacts (reports, charts, interactive views) do not need a server-backed Space up front. Requiring users or agents to decide before creating a file whether it should be an HTML file or a Space adds unnecessary friction.

At the same time, Spaces provide capabilities that a bare file on a host filesystem cannot:

- **Server-side persistence:** schema-validated, versioned collections (`data/`) that survive host or sandbox shutdown.
- **Sharing and ACLs:** viewer/editor/manager permissions (`SpaceAccess`) and a hosted `/space/{id}` URL without exposing the host filesystem.
- **Isolated data namespaces:** each Space owns a dedicated data store, preventing arbitrary HTML from reading another Space’s records.

Treating any HTML file as a local draft and promoting it on demand keeps the existing Space storage and ACL model unchanged while removing the up-front choice.

## Lifecycle

### 1. Local preview (unpromoted HTML)

Any `.html` / `.htm` file opened in the file viewer renders immediately with no server Space object:

- **Plain HTML** (no Space SDK usage) renders in `HtmlCommentViewer` with review comments and zoom.
- **SDK-enabled HTML** (HTML whose `<script>` calls `window.omnigent` or that embeds `<script type="application/json" id="omnigent-space-manifest">`) renders inside `SpaceFrame` in preview mode, backed by an ephemeral in-memory data store (`createPreviewRpc`) seeded from `collection_defaults` if declared.
  - When the page calls the Data API (`data.v1.*`) or declares `data.read` / `data.write`, the preview shows a banner noting that data is local and offering **Publish to persist data** (or **Update Space** / **Open Space** once promoted).
  - Local previews never connect to any Space’s live server data.
- **Offline rendering:** An HTML file written to degrade gracefully when `window.omnigent` is absent (for example reading embedded JSON or falling back to local state) can still be opened outside Omnigent as a normal HTML document.

### 2. Promotion and updates

Promoting an HTML file turns it into a Space using the existing `/v1/spaces` routes:

1. **Create (first publish, or "Publish as new Space"):**
   - Creates a Space named from the manifest `name`, else `<title>`, else the filename without extension.
   - Embeds `<meta name="omnigent-space-id" content="<space_id>" />` in the published revision’s HTML `<head>`.
   - Uploads a revision (`POST /v1/spaces/{id}/revisions`) and publishes it (`POST /v1/spaces/{id}/publish`). If upload or publish fails, the unbuilt Space is discarded (`DELETE /v1/spaces/{id}?if_unbuilt=true`) so failed promotions leave no empty drafts.
   - Writes the `<meta>` tag back to the source file only when the backing store supports atomic conditional replacement so concurrent agent or editor edits are never overwritten. Where conditional writes are not available (including the current workspace `PUT /filesystem/{path}` route and read-only project files), automatic write-back is skipped and a tab-scoped `file -> { spaceId, replacedMetaId }` override is kept in `sessionStorage` (note: another tab or browser without the inline `<meta>` tag will not see that session-only link and can offer publication again).
2. **Update (existing Space):**
   - Requires `SpacePermissions.publish` on the target Space.
   - Uploads and publishes a new revision. When the HTML does not carry an inline manifest and the Space already has a published revision, the upload passes `base_revision_id` so the Space’s existing `capabilities`, `collections`, `collection_scopes`, `constraints`, `actions`, `guide`, and `automation` carry over unchanged; if local preview observed new `data.v1.*` collection names or writes, only those new schemas and required data capabilities are merged (read-only preview activity on existing collections never widens a read-only Space to `data.write`).
3. **Share:**
   - Clicking **Share** on an unpromoted HTML file promotes it first, then opens the standard Space Share dialog (`PermissionsModal`).
   - Clicking **Share** on a linked Space with unpublished changes updates the Space first (when the viewer has `publish`), then opens Share.

## Inline HTML metadata

Two optional tags make an HTML file self-describing while remaining inert when opened offline:

### Space ID link

```html
<meta name="omnigent-space-id" content="0123456789abcdef0123456789abcdef" />
```

The `content` must match `SPACE_ID_PATTERN` (`^[a-z0-9][a-z0-9_-]{0,63}$`). Embedding the ID in `<head>` lets the link survive file moves and renames without a sidecar file.

### Optional Space manifest

```html
<script type="application/json" id="omnigent-space-manifest">
{
  "name": "Team checklist",
  "capabilities": ["data.read", "data.write"],
  "collections": {
    "items": {
      "type": "object",
      "properties": { "title": { "type": "string" }, "done": { "type": "boolean" } },
      "required": ["title", "done"],
      "additionalProperties": false
    }
  }
}
</script>
```

Supported fields mirror `CreateSpaceRevisionRequest`: `name`, `capabilities`, `collections`, `collection_scopes`, `collection_defaults`, `constraints`, `actions`, `guide`, and `automation`.

- Plain HTML needs no manifest; it publishes with `capabilities: []` and `collections: {}`.
- If an SDK-enabled page calls `data.v1.*` in local preview without a manifest, promotion declares `["data.read", "data.write"]` and open object schemas (`{"type": "object", "additionalProperties": true}`) for the collections observed in preview so its writes succeed immediately.

## Security and ACL model

- **ACL model is unchanged:** `SpaceAccess` (`read`, `write_data`, `publish`, `manage`, `use_template`) and `SpaceStore` (`code/` and `data/` separation) remain the sole source of truth for Space permissions.
- **`<meta name="omnigent-space-id">` is an untrusted hint, never authorization:**
  - Opening or editing an HTML file never auto-publishes. Every create or update is an explicit user action.
  - A local HTML preview never sends live Data API calls to the referenced `space_id`. Live data is accessed only after opening the published Space (`/space/{id}`), where the server serves the published revision and the host binds the sandbox to that Space. This prevents an untrusted HTML file from naming another Space’s ID to read or modify its records.
  - Update and Share actions check the viewer’s server-returned `SpacePermissions` and display the Space’s server-side name.
- **Copied or committed files:** Copying a promoted HTML file copies its `<meta>` tag. The toolbar offers **Publish as new Space** alongside **Update** (and as the only publish action when the viewer lacks `publish` access on the referenced Space). Publishing as a new Space replaces the `<meta>` tag with the new ID.

## File viewer toolbar states

When `spaces` is enabled and a non-truncated HTML file is open (outside diff view):

| Link and access state | Primary actions | Secondary actions (`⋯` menu) |
| --- | --- | --- |
| No `space_id`, or Space deleted / inaccessible | **Publish as Space**, **Share** *(when sharing is available)* | — |
| Linked Space, viewer can `publish`, file differs from published revision | **Update Space** *(tooltip names the Space)*, **Open Space**, **Share** *(when `manage` + sharing)* | **Publish as new Space** |
| Linked Space, viewer can `publish`, file matches published revision | **Open Space**, **Share** *(when `manage` + sharing)* | **Publish as new Space** |
| Linked Space, viewer cannot `publish` | **Publish as new Space**, **Share** *(when sharing is available)*, **Open Space** *(when viewer can `read`)* | — |

HTML equality ignores `<meta name="omnigent-space-id">` differences and line-ending differences (`\r\n` vs `\n`), so read-only files whose write-back was skipped still report "up to date" immediately after promotion.

## Scope and follow-ups

Included in this change:

- Inline `<meta name="omnigent-space-id">` and `<script id="omnigent-space-manifest">` parsing and write-back helpers.
- Promotion and update orchestration with failed-create cleanup and stale-edit write-back protection.
- Ephemeral SDK preview in the HTML file viewer with the "Publish to persist data" banner.
- File viewer toolbar actions (**Publish as Space**, **Update Space**, **Open Space**, **Share**, **Publish as new Space**).

Deferred follow-ups:

- Atomic conditional filesystem writes (`If-Match` / expected content hash) so `FileViewer` can safely write `<meta name="omnigent-space-id">` back to workspace files without a read/write race.
- Bundling or warning about local relative assets (`./style.css`, `./image.png`) when promoting multi-file HTML folders.
- Standalone offline SDK shim helper for pages exported outside Omnigent.
- Server-persisted `source -> space_id` links for immutable read-only artifacts across browser sessions.
