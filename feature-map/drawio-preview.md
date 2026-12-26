# draw.io diagram preview

draw.io files (`.drawio` and `.dio`) can be viewed as the drawn diagram in the file viewer, not only as XML. The drawing can be zoomed and panned, a file with several pages shows a tab per page, and the Source toggle shows the XML.

## Sub-features

- `diagram-open`: a `.drawio` or `.dio` file opens on the drawing, unless the viewer was last left on Source or on the diff, or the link names a line or a comment. The shared Preview ↔ Source toggle switches to the XML and back.
- `diagram-pages`: a file with more than one page shows a tab per page, named as in draw.io ("Page N" when unnamed), in one row that scrolls sideways. Left and Right move between tabs. Switching page resets the zoom.
- `diagram-zoom`: the wheel or a trackpad pinch zooms toward the pointer, dragging pans, and a two-finger pinch zooms on touch. The toolbar zooms in and out, shows the zoom level (clicking it resets), and downloads the page as SVG.
- `diagram-labels`: formatted labels keep their bold, colour, line breaks, lists and tables. Plain labels show any markup as text.
- `diagram-pictures`: a picture stored in the file as a shape's image is drawn. A picture the file only links to is left out, and so is a picture inside a formatted label and a page's background picture.
- `diagram-compressed`: pages saved compressed draw like uncompressed ones.
- `diagram-errors`: a message that points to Source replaces the drawing when the file isn't a draw.io diagram, has no pages, has a page that holds something other than cells or whose cells contain each other in a loop, or has more than 5,000 cells. A file larger than the server's preview limit says it is too large to draw.

## How to get to it (user POV)

- Files: open the Files panel, choose Explore or Changes, and select a `.drawio` file.
- Chat file link: click a link to a workspace `.drawio` file in an agent's reply.
- Deep link: open a conversation URL with `?file=docs/flow.drawio`.
- Tool row: click the path on an agent's Read, Write or Edit row for a diagram file.
- Agent API: ask the agent to use `ui_open_file` with a workspace-relative path.
- Comments and content search: a `?comment=` link, a comment picked in the Comments panel, or a search match opens Source, where lines and comment anchors show; View preview switches back to the drawing.
- Mobile web: the same entry points at a narrow viewport; pinch to zoom.

## Driving it with the repro environment

Preconditions: install this checkout's web dependencies. The component checks need nothing else. No browser test covers this feature yet, so the entry points are checked by hand.

- Component checks: `pnpm --filter web test src/shell/drawioRender.test.ts src/shell/DrawioPreview.test.tsx src/shell/CodeViewer.test.tsx src/shell/FileViewer.test.tsx src/components/ImageLightbox.test.tsx`. They cover reading plain and compressed pages, hostile files, page tabs, the viewer choosing the drawing or Source (including comment links), and the zoom controls. The sample file `checkout.drawio` is hand-written in draw.io's file format.
- Storybook: `Components/Shell/DrawioPreview` shows the sample file.
- Files, chat link and tool row: with a runner online, ask the agent to write a two-page draw.io diagram with a few shapes, connectors and a bold label to `docs/flow.drawio`. Open it from the Files panel, from the link in the agent's reply, and from the path on its Write row. Each shows the drawing with two page tabs.
- Deep link and Agent API: open the conversation URL with `?file=docs/flow.drawio`, then ask the agent to open the file with `ui_open_file`. Each shows the drawing.
- Zoom and pages: zoom with the wheel, drag to pan, switch pages, reset the zoom, switch to Source and back, and download a page.
- Comments: in Source, leave a comment on a line, then open it from the Comments panel while on the drawing. The viewer switches to Source at that line; View preview returns to the drawing.
- Mobile web: repeat the Files step at a phone-width viewport and pinch to zoom.
- Real files: open a diagram saved from the draw.io app, including one with an embedded picture.

## Gotchas

- Only draw.io's core shapes are drawn as themselves. Shapes from its extra libraries (cloud provider icons, BPMN, cylinders and similar) draw as plain boxes with their label.
- Nothing is fetched from outside the file, so linked pictures and web fonts are missing rather than loaded.
- The drawing uses the page's background colour when the file gives one as a hex colour, and white otherwise, in both light and dark themes.
- The preview is read-only. Edit the XML in Source, or the file in draw.io.
- Comments can't be anchored on the drawing; they attach to lines in Source.
- Find in file has nothing to search on the drawing; switch to Source to search the XML.
