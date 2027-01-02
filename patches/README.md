# Dependency patches

`@tiptap/react@3.31.4` adapts the selection containment check from
https://github.com/ueberdosis/tiptap/pull/8436
(head `8a38167d0b74cc52834d61430d7c9c1e5e10958e`). Reading the DOM selection
while mounting every React node view forces repeated browser layout. Only the
node containing the editor selection needs to capture and restore it when
moving its content DOM. The source and both shipped JavaScript entry points
are patched; source maps remain upstream's.

Remove the selection hunks when upgrading to a TipTap release containing the fix.
Validate code-block editing and selection preservation, including read-only
selection, when changing it.

The same package patch also contains a locally authored renderer-registry
optimization. Upstream copies the entire registry on every registration and
removal, making a batch of node views quadratic. A mutable Map with a cached
immutable object snapshot makes writes constant-time and copies only when React
reads after a write. Published snapshots remain unchanged, repeated reads return
the same object, and subscriber notification timing is unchanged. Interleaving
every write with a read still requires a full snapshot per write.

Remove the registry hunks when upstream provides equivalent batching without
per-write registry copies. Validate snapshot identity, batched notifications,
and mounted code-block replacement, removal, and undo with
`TipTapRendererRegistry.test.tsx`, `TipTapNodeViewSelection.test.tsx`, and the
standard journeys in `feature-map/markdown-editor.md`.

## `@pierre/diffs@1.3.6`

Adds an engine-owned scroll signal to `CodeView`. `subscribeToScroll` listeners
get a third argument, `{ engineOwned }`, which is true when a scroll landed
exactly where the view's own scroll correction (`applyScrollFix`) put the DOM.
The engine records the actual, rounded position after a write that moved the
view; a write that didn't move it claims nothing, and `reset()` forgets it.
Both `dist/components/CodeView.js` and its `.d.ts` are patched; source maps
remain upstream's.

The rich diff review uses it to keep a reader's place when a preview's width
changes. Without it, the review told the view's own late corrections from
someone else's scroll (find in page, assistive technology, a script) only by
time, and on a slow machine it gave way to the view's own correction.

Remove the patch once `@pierre/diffs` ships an equivalent signal, and switch
`DiffReview` to it.
`engineScrollOwnership.test.ts` fails if a version bump drops the signal. Once
the diff review lands, `previewWidthAnchor.test.ts` also covers its use.

The same patch, marked `OMNIGENT-PATCH(missing-diff-row)`, turns a diff row with no line
on either side into a failure for that file. Upstream throws a bare message, and `FileDiff`
prints it with its stack inside the file and logs it on every render. Patched, the renderer
throws a `DiffMissingRowError` whose `missingRow` names the row's type and which side was
short, and `FileDiff` hands any render error to a new `onRenderError(error, fileDiff)` option
instead, when one is set. `CodeView` passes it through as a shared item callback. The review
shows a note in place of that file's diff and logs the failure's shape to the console.
Remove these hunks once upstream lets a caller own render errors.
`renderErrorHandling.test.ts` fails if a version bump drops them, and
`DiffReview.library.test.tsx` ("a file the library can't draw") covers the review's use.

## `@radix-ui/react-hover-card@1.2.1`

Clears a hover card's pending open timer before scheduling another, and its pending close
timer likewise. Upstream keeps one ref for each and overwrites it, so the first of two open
or close requests is never cleared. A click on a trigger points at it, then focuses it, so
the card asks to open twice. The orphaned timer then opens a card after the pointer and
focus have left, shuts it again just after the pointer comes back, or calls `onOpenChange`
after the card has unmounted. In vitest, that late call can land after jsdom's teardown,
where React's `setState` throws `window is not defined`. Both `dist/index.mjs` and
`dist/index.js` are patched; source maps remain upstream's.

1.2.2, the latest release when the patch was written, has the same code. On an upgrade, redo
the patch for the new version, or drop it once upstream clears the previous timer.
`components/ui/hover-card.test.tsx` fails if a version bump drops the fix.

## `@radix-ui/react-menu@2.2.1`

Records the pointer's horizontal direction when it leaves a menu item, before deciding whether
it is heading for an open submenu. Upstream updates the direction only from `pointermove` on the
menu, which runs after the item's own handlers, and starts it as `right`. After a vertical
approach, leaving a trigger toward a submenu that opened to the left read as moving away: the
parent menu took focus and the submenu closed before the pointer reached it. Both
`dist/index.mjs` and `dist/index.js` are patched; source maps remain upstream's.

2.2.2 corrects the direction for the leave check alone (radix-ui/primitives#4037), so the first
move onto a parent-menu item after the leave still read the stale direction. 2.3.3 records the
leave as this patch does, so drop the patch when upgrading to 2.3.3 or later.
`components/composer/HarnessPicker.test.tsx` ("left submenu ... after a vertical approach")
fails if a version bump drops the fix.

## `streamdown@2.5.0`

Backports the element re-render fix from streamdown 2.6.0
(vercel/streamdown commit `89c687789aebe46469c6597e34657146763acaa7`). Upstream memoizes
each Markdown element on its `className` and source position alone and ignores its children.
An edit that keeps every touched element's line and column, such as one hash replaced by
another, leaves the old text on screen. A list or table whose bounds stay the same also
keeps every stale row inside it. The patch compares every prop except `node` with
`Object.is` for all element components, and the code component also compares the fence's
`metastring`. Only `dist/chunk-BO2N2NFS.js` is patched; the block-level memo still skips
blocks whose source is unchanged.

Drop the patch when upgrading to streamdown 2.6.0 or later. `ai-elements/message.test.tsx`
("renders the new text of … edited in place") and both `PullRequestDetails.test.tsx`
description-save tests fail if a version bump drops the fix without upstream's.
