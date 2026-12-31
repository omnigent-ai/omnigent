// Guards authenticated Markdown file navigation, native downloads, comment targets, and preview formats.
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useMutation } from "@tanstack/react-query";
import { RoutingProvider, basenamedRouting } from "@/lib/routing";
import { isDatabricksWorkspace, setOmnigentHostConfig } from "@/lib/host";
import { DisplayedTranscriptContext } from "@/components/chat/displayedTranscript";
import { ComposerSessionLinksMenu } from "@/components/composer/ComposerSessionLinks";
import {
  pinSessionLink,
  resetPinnedSessionLinksForTests,
  usePinnedSessionLinks,
} from "@/lib/pinnedSessionLinks";
import { isProjectTextFile } from "@/lib/attachments";
import { FilePathAwareMessageResponse, WorkspaceFileLink } from "@/components/blocks/ChatMarkdown";
import { projectLinkHref } from "@/lib/projectLinkUrl";
import { FactoryTicketDescription } from "./FactoryTicketInlineEditor";
import { FactoryTicketDecision } from "./FactoryTicketDecisionPanel";
import { FactoryTicketFinalResult } from "./FactoryTicketFinalResult";
import { FactoryTicketAttachments } from "./FactoryTicketAttachments";
import { FoldedTicketMarkdown, TicketMarkdown } from "./FactoryTicketMarkdown";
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

const linkedProjectId = "b".repeat(32);
const fileId = "a".repeat(32);
const reportLink = `[report](/v1/projects/${linkedProjectId}/files/${fileId}/content)`;
const noAction = () => {};
afterEach(resetPinnedSessionLinksForTests);

function StoredPins() {
  const pins = usePinnedSessionLinks("session");
  return <output aria-label="Stored pins">{pins.map((pin) => pin.target).join(" ")}</output>;
}

// JSDOM cannot navigate a popup; load the actual click destination in the app router.
async function openViewerPage(link: HTMLElement, state: Awaited<ReturnType<typeof serve>>) {
  let destination = "";
  const popup = vi
    .spyOn(window, "open")
    .mockReturnValue({ document: window.document, opener: null } as Window);
  const navigate = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
    this: HTMLAnchorElement,
  ) {
    destination = this.href;
  });
  try {
    expect(fireEvent.click(link)).toBe(false);
    expect(popup).toHaveBeenCalledWith("about:blank", "_blank");
    expect(new URL(destination).pathname).toBe(`/workspace/omnigent/projects/${linkedProjectId}`);
  } finally {
    popup.mockRestore();
    navigate.mockRestore();
  }
  cleanup();
  const destinationUrl = new URL(destination);
  mount(<ProjectFileViewerHost projectId={linkedProjectId} level={1} />, undefined, [
    destinationUrl.pathname + destinationUrl.search,
  ]);
  expect(await screen.findByRole("dialog")).toBeVisible();
  expect(await screen.findByText(state.content as string, {}, { timeout: 5000 })).toBeVisible();
  expect(state.requests.some(({ url }) => url.pathname.endsWith(`/files/${fileId}/content`))).toBe(
    true,
  );
}

it("hides the attachment marker without a project while preserving authored link titles", async () => {
  mount(
    <TicketMarkdown>
      {
        '[attachment](https://example.com/notes "omnigent-ticket-text-attachment") and [guide](https://example.com/guide "Guide title")'
      }
    </TicketMarkdown>,
  );
  expect(await screen.findByRole("link", { name: "attachment" })).not.toHaveAttribute("title");
  expect(screen.getByRole("link", { name: "guide" })).toHaveAttribute("title", "Guide title");
});

function AskCard() {
  const answer = useMutation({ mutationFn: async (_text: string) => {} });
  return (
    <FactoryTicketDecision
      projectId={linkedProjectId}
      ask={{ reason: "question", question: reportLink, responders: ["reader@example.com"] }}
      viewerId="reader@example.com"
      identities={undefined}
      canAnswer={false}
      answer={answer}
    />
  );
}

it.each(["description", "ask card", "final result", "folded comment"])(
  "opens a project file from the embedded ticket %s without a raw API anchor",
  async (surface) => {
    const state = await serve("reader@example.com");
    expect(isDatabricksWorkspace()).toBe(true);
    Object.assign(state.file, { id: fileId, user_id: "reader@example.com" });
    state.onRequest = ({ url }) => {
      if (url.pathname.endsWith(`/files/${fileId}`)) return json(state.file);
      if (url.pathname.endsWith("/final-result"))
        return json({
          stage_id: "done",
          last_position: 1,
          stage_settings_fingerprint: "settings",
          state: "present",
          result: {
            event_id: "result",
            position: 1,
            text: reportLink,
            user_id: "reader@example.com",
            session_id: null,
            created_at: 0,
          },
        });
      return undefined;
    };
    const ui =
      surface === "description" ? (
        <FactoryTicketDescription
          projectId={linkedProjectId}
          description={reportLink}
          value={reportLink}
          canEdit={false}
          editing={false}
          busy={false}
          saving={false}
          onChange={noAction}
          onSave={noAction}
          onStart={noAction}
          onCancel={noAction}
        />
      ) : surface === "ask card" ? (
        <AskCard />
      ) : surface === "final result" ? (
        <FactoryTicketFinalResult
          projectId={linkedProjectId}
          ticket={{ id: "ticket", stage_id: "done", last_position: 1 }}
          fingerprint="settings"
          active
          updating={false}
          fallbackSessionId={null}
        />
      ) : (
        <FoldedTicketMarkdown projectId={linkedProjectId}>{reportLink}</FoldedTicketMarkdown>
      );
    mount(<RoutingProvider value={basenamedRouting("/workspace/omnigent")}>{ui}</RoutingProvider>);
    const link = await screen.findByRole("link", { name: "report" });
    const fileRequests = () =>
      state.requests.filter(({ url }) => url.pathname.includes(`/files/${fileId}`));
    await act(async () => {});
    expect(fileRequests()).toHaveLength(0);
    fireEvent.click(link);
    expect(await screen.findByRole("dialog")).toBeVisible();
    // The first viewer also loads the editor bundle lazily.
    expect(await screen.findByText(state.content as string, {}, { timeout: 5000 })).toBeVisible();
    expect(fileRequests().length).toBeGreaterThan(0);
    for (const anchor of window.document.querySelectorAll("a[href]"))
      expect(new URL((anchor as HTMLAnchorElement).href).pathname).not.toMatch(/^\/v1\//);
    expect(new URL((link as HTMLAnchorElement).href).pathname).toBe(
      `/workspace/omnigent/projects/${linkedProjectId}`,
    );
    expect(new URL((link as HTMLAnchorElement).href).searchParams.get("artifact")).toBe(fileId);
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: /close/i }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    if (surface !== "description") return;
    for (const options of [
      { ctrlKey: true },
      { metaKey: true },
      { shiftKey: true },
      { altKey: true },
      { button: 1 },
    ]) {
      expect(fireEvent.click(link, options)).toBe(true);
      expect(screen.queryByRole("dialog")).toBeNull();
    }
    link.setAttribute("download", "report.md");
    expect(fireEvent.click(link)).toBe(true);
    expect(screen.queryByRole("dialog")).toBeNull();
    link.removeAttribute("download");
  },
  10000,
);

it("gives chat file links a viewer route while preserving saved destinations and downloads", async () => {
  const state = await serve("reader@example.com");
  Object.assign(state.file, {
    id: fileId,
    url: `/v1/projects/${linkedProjectId}/files/${fileId}/content`,
  });
  state.onRequest = ({ url }) =>
    url.pathname.endsWith(`/files/${fileId}`) ? json(state.file) : undefined;
  const href = `/v1/projects/${linkedProjectId}/files/${fileId}/content`;
  const routing = basenamedRouting("/workspace/omnigent");
  mount(
    <RoutingProvider value={routing}>
      <FilePathAwareMessageResponse>{reportLink}</FilePathAwareMessageResponse>
      <WorkspaceFileLink href={`${href}?comment=target`}>review</WorkspaceFileLink>
      <WorkspaceFileLink href={href} download="report.md">
        download
      </WorkspaceFileLink>
      <WorkspaceFileLink href={`https://files.example.com${href}`}>external</WorkspaceFileLink>
    </RoutingProvider>,
  );
  const viewer = new URL((screen.getByRole("link", { name: "report" }) as HTMLAnchorElement).href);
  expect(viewer.pathname).toBe(`/workspace/omnigent/projects/${linkedProjectId}`);
  expect(viewer.searchParams.get("artifact")).toBe(fileId);
  expect(projectLinkHref(`${window.location.origin}${href}`)).toBe(
    `${window.location.origin}${href}`,
  );
  expect(
    new URL(
      (screen.getByRole("link", { name: "review" }) as HTMLAnchorElement).href,
    ).searchParams.get("comment"),
  ).toBe("target");
  expect(screen.getByRole("link", { name: "external" })).toHaveAttribute(
    "href",
    `https://files.example.com${href}`,
  );
  const download = screen.getByRole("link", { name: "download" });
  expect(new URL((download as HTMLAnchorElement).href).pathname).toBe(href);
  expect(fireEvent.click(download)).toBe(true);
  expect(screen.queryByRole("dialog")).toBeNull();
  await openViewerPage(screen.getByRole("link", { name: "report" }), state);
});

it("keeps query-based downloads raw in chat and Markdown Preview", async () => {
  const state = await serve();
  const href = "/v1/projects/project/files/other/content?download=1";
  state.content = `[Preview download](${href})`;
  const checkDownload = async (surface: "Chat" | "Preview") => {
    mount(
      surface === "Chat" ? (
        <WorkspaceFileLink href={`${window.location.origin}${href}`}>
          Chat download
        </WorkspaceFileLink>
      ) : (
        <ProjectFileViewerHost projectId="project" level={1} />
      ),
      undefined,
      ["/?artifact=file"],
    );
    const link = (await screen.findByRole("link", {
      name: `${surface} download`,
    })) as HTMLAnchorElement;
    expect(link.href).toBe(`${window.location.origin}${href}`);
    for (const options of [{}, { ctrlKey: true }, { metaKey: true }, { button: 1 }]) {
      expect(fireEvent.click(link, options)).toBe(true);
    }
    if (surface === "Preview") expect(screen.getByRole("dialog")).toBeVisible();
    await act(async () => {});
    expect(state.requests.some(({ url }) => url.pathname.endsWith("/files/other"))).toBe(false);
    cleanup();
  };
  await checkDownload("Chat");
  await checkDownload("Preview");
  expect(state.requests.some(({ url }) => url.pathname.endsWith("/files/other"))).toBe(false);
});

it.each(["legacy", "composer"])(
  "opens a %s content pin in the viewer without changing its stored URL",
  async (source) => {
    const state = await serve("reader@example.com");
    Object.assign(state.file, {
      id: fileId,
      url: `/v1/projects/${linkedProjectId}/files/${fileId}/content`,
    });
    state.onRequest = ({ url }) =>
      url.pathname.endsWith(`/files/${fileId}`) ? json(state.file) : undefined;
    setOmnigentHostConfig({ fetcher: globalThis.fetch, serverIdentity: "https://app.example.com" });
    const href = `/v1/projects/${linkedProjectId}/files/${fileId}/content`;
    if (source === "legacy")
      expect(
        pinSessionLink("session", {
          kind: "url",
          target: `${window.location.origin}${href}`,
          label: "report",
        }),
      ).toBe("pinned");
    mount(
      <RoutingProvider value={basenamedRouting("/workspace/omnigent")}>
        <DisplayedTranscriptContext.Provider value="session">
          <WorkspaceFileLink href={`${window.location.origin}${href}`}>report</WorkspaceFileLink>
        </DisplayedTranscriptContext.Provider>
        <ComposerSessionLinksMenu conversationId="session" />
        <StoredPins />
      </RoutingProvider>,
    );
    if (source === "legacy")
      expect(screen.getByRole("button", { name: "Unpin report" })).toHaveAttribute(
        "aria-pressed",
        "true",
      );
    fireEvent.click(screen.getByRole("button", { name: "Session links" }));
    if (source === "composer") {
      fireEvent.change(screen.getByRole("textbox", { name: "Link to pin" }), {
        target: { value: `${window.location.origin}${href}` },
      });
      fireEvent.click(screen.getByRole("button", { name: "Pin" }));
    }
    expect(screen.getByTestId("chat-link-pin")).toHaveAccessibleName("Unpin report");
    expect(screen.getByTestId("chat-link-pin")).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByLabelText("Stored pins").textContent).toBe(
      `${window.location.origin}${href}`,
    );
    const menu = await screen.findByRole("dialog", { name: "Session links" });
    const link = within(menu).getByRole("link") as HTMLAnchorElement;
    if (source === "legacy") expect(link).toHaveAccessibleName(/report/);
    expect(new URL(link.href).pathname).toBe(`/workspace/omnigent/projects/${linkedProjectId}`);
    expect(new URL(link.href).searchParams.get("artifact")).toBe(fileId);
    await openViewerPage(link, state);
  },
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
    fireEvent.click(await screen.findByRole("link", { name: "Open design" }));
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

it("keeps linked media previews as viewer-page anchors without a nested viewer trigger", async () => {
  const state = await serve("reader@example.com");
  Object.assign(state.file, { id: fileId, content_type: "video/mp4" });
  state.onRequest = ({ url }) =>
    url.pathname.endsWith(`/files/${fileId}`) ? json(state.file) : undefined;
  const href = `/v1/projects/${linkedProjectId}/files/${fileId}/content`;
  mount(
    <TicketMarkdown projectId={linkedProjectId}>{`[![Preview](${href})](${href})`}</TicketMarkdown>,
  );
  const link = await screen.findByRole("link");
  const destination = new URL((link as HTMLAnchorElement).href);
  expect(destination.pathname).toBe(`/projects/${linkedProjectId}`);
  expect(destination.searchParams.get("artifact")).toBe(fileId);
  expect(link.querySelector("button")).toBeNull();
  expect(fireEvent.click(link, { ctrlKey: true })).toBe(true);
  expect(screen.queryByRole("dialog")).toBeNull();
});
