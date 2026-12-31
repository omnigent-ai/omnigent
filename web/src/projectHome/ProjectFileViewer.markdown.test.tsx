import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { expect, it } from "vitest";
import { isProjectTextFile } from "@/lib/attachments";
import { FactoryTicketAttachments } from "./FactoryTicketAttachments";
import { TicketMarkdown } from "./FactoryTicketMarkdown";
import { FactoryTicketOutputLink } from "./FactoryTicketOutputLink";
import { ProjectFilesView } from "./ProjectFilesView";
import { ProjectFileViewerHost } from "./ProjectFileViewer";
import { json, mount, serve } from "./projectFileViewerTestUtils";

const document = `# Example design

| Component | Decision |
| --- | --- |
| Preview | Render Markdown |

See the [design guide](https://example.com/design).
`;
const markdownTypes = [
  "application/octet-stream",
  "text/md",
  "text/x-web-markdown",
  "application/markdown",
];
const entries = ["Board Files", "artifact", "output", "attachment", "Markdown link"] as const;
const names = ["notes.md", "notes.MD", "notes.markdown", "ticket-2-example-design.md"];
const cases = entries.flatMap((entry) =>
  markdownTypes.flatMap((mime) => names.map((name) => ({ entry, mime, name }))),
);

it.each(cases)("renders $entry: $mime, $name", async ({ entry, mime, name }) => {
  const state = await serve();
  const id = "a".repeat(32);
  const projectId = "b".repeat(32);
  Object.assign(state.file, { id, filename: name, content_type: mime });
  state.content = document;
  state.onRequest = ({ url }) =>
    url.pathname.endsWith(`/files/${id}`) ? json(state.file) : undefined;
  localStorage.setItem("omnigent:file-view-preferences", '{"previewableViewMode":"source"}');
  if (entry === "Board Files") {
    mount(
      <ProjectFilesView projectId={projectId} projectName="Example" canEdit={false} level={1} />,
    );
    fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
  } else if (entry === "artifact") {
    mount(<ProjectFileViewerHost projectId={projectId} level={1} />, undefined, [
      `/?artifact=${id}`,
    ]);
  } else if (entry === "output") {
    mount(
      <FactoryTicketOutputLink
        projectId={projectId}
        payload={{
          type: "file",
          kind: "artifact",
          file_id: id,
          filename: name,
          content_type: mime,
        }}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name }));
  } else if (entry === "attachment") {
    mount(<FactoryTicketAttachments projectId={projectId} ticketId="ticket" canEdit={false} />);
    fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
  } else {
    mount(
      <TicketMarkdown projectId={projectId}>
        {`[Open design](/v1/projects/${projectId}/files/${id}/content "omnigent-ticket-text-attachment")`}
      </TicketMarkdown>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Open design" }));
  }
  expect(await screen.findByRole("heading", { name: "Example design" })).toBeVisible();
  expect(screen.getByRole("table")).toBeVisible();
  expect(screen.getByRole("link", { name: "design guide" })).toHaveAttribute(
    "href",
    "https://example.com/design",
  );
});

it.each(markdownTypes)(
  "handles MIME parameters and uppercase multi-dot suffixes: %s",
  async (mime) => {
    const state = await serve();
    Object.assign(state.file, {
      filename: "notes.v2.MARKDOWN",
      content_type: `${mime}; charset=utf-8`,
    });
    state.content = document;
    mount();
    expect(await screen.findByRole("heading", { name: "Example design" })).toBeVisible();
    expect(screen.getByRole("table")).toBeVisible();
    expect(screen.getByRole("link", { name: "design guide" })).toBeVisible();
  },
);

it.each([
  ["application/octet-stream", "notes.mdx"],
  ["text/md", "notes.mdx"],
  ["text/x-web-markdown", "notes.mdx"],
  ["text/csv", "notes.md"],
  ["application/pdf", "notes.md"],
  ["image/png", "notes.md"],
  ["application/x-example", "notes.md"],
  ["text/x-example", "notes.md"],
])("keeps other formats out of Markdown: %s, %s", async (mime, name) => {
  const state = await serve();
  Object.assign(state.file, { filename: name, content_type: mime });
  state.content = document;
  mount();
  const dialog = await screen.findByRole("dialog");
  await waitFor(() => expect(within(dialog).queryByText(/Loading/)).toBeNull());
  expect(within(dialog).queryByRole("heading", { name: "Example design" })).toBeNull();
  if (mime === "application/pdf" || mime === "image/png") {
    expect(isProjectTextFile(mime, name)).toBe(false);
    expect(state.requests.some(({ url }) => url.pathname.endsWith("/content"))).toBe(true);
    expect(within(dialog).queryByText(/Preview unavailable/)).toBeNull();
  } else if (
    mime === "application/x-example" ||
    (mime === "application/octet-stream" && name.endsWith("mdx"))
  ) {
    expect(await within(dialog).findByText(/Preview unavailable/)).toBeVisible();
  } else {
    expect(state.requests.some(({ url }) => url.pathname.endsWith("/content"))).toBe(true);
  }
});

it("applies the text preview size gate to application/markdown", async () => {
  const state = await serve();
  Object.assign(state.file, { content_type: "application/markdown", bytes: 2 * 1024 * 1024 + 1 });
  mount();
  expect(
    await screen.findByText("File is too large to preview. Download to open it."),
  ).toBeVisible();
  expect(state.requests.some(({ url }) => url.pathname.endsWith("/content"))).toBe(false);
});
