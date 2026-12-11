// PullRequestTitle and PullRequestDescription against the real details hook, with
// fetch stubbed: edits post what the editor shows and settle to the host's answer,
// a draft outlives the Summary tab unmounting, and pasted media upload into the draft.

import { PullRequestCommentComposer } from "./PullRequestCommentComposer";
import { PullRequestReviewThread } from "./PullRequestReviewThread";
import { PullRequestReviewBody } from "./PullRequestReviewBody";
import { parsePatchFiles } from "@pierre/diffs";
import type { ReviewThread } from "@/lib/pullRequestReviewThreads";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import type {
  PullRequestAttachment,
  PullRequestComment,
  PullRequestInfo,
} from "@/newPullRequestPage/hooks/usePullRequests";
import { attachmentMarkdown } from "@/markdownEditor/pullRequestAttachments";
import { PullRequestImageScope } from "@/pullRequestPage/PullRequestPageImage";
import { TooltipProvider } from "@/components/ui/tooltip";
import {
  insertOnOwnLine,
  PullRequestDescription,
  PullRequestTitle,
  rememberUploadedImage,
  resetPullRequestDescriptionDrafts,
} from "./PullRequestDetails";

vi.mock("@/lib/pullRequestRpc", async (importOriginal) =>
  (await import("@/test/pullRequestRpcOverRest")).pullRequestRpcOverRest(await importOriginal()),
);

const PR_URL = "https://github.com/acme/app/pull/7";
const INFO_KEY = ["pr-page-github-info", "conv_1", PR_URL];
const DETAILS_PATH = "/v1/sessions/conv_1/resources/github/details";
const ATTACHMENTS_PATH = "/v1/sessions/conv_1/resources/github/attachments";
const ASSET_URL = "https://github.com/user-attachments/assets/0f1e2d3c-aaaa-bbbb-cccc-1234567890ab";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  resetPullRequestDescriptionDrafts();
});

interface PendingRequest<T> {
  body: T;
  respond: (response: Response) => void;
  reject: (error: Error) => void;
}

/** Stub fetch: details posts and uploads wait for the test to answer. */
function stubFetch() {
  const edits: PendingRequest<Record<string, unknown>>[] = [];
  const uploads: PendingRequest<FormData>[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const { pathname } = new URL(String(input), "http://localhost");
      return new Promise<Response>((respond, reject) => {
        if (
          pathname === DETAILS_PATH ||
          pathname.endsWith("/github/comments") ||
          pathname.endsWith("/replies")
        )
          edits.push({ body: JSON.parse(String(init?.body)), respond, reject });
        else if (pathname === ATTACHMENTS_PATH)
          uploads.push({ body: init?.body as FormData, respond, reject });
        else respond(new Response("{}", { status: 404 }));
      });
    }),
  );
  return { edits, uploads };
}

/** Stub jsdom's missing object URLs, numbering each copy. */
function stubObjectUrls() {
  const created: Blob[] = [];
  const revoked: string[] = [];
  const original = { createObjectURL: URL.createObjectURL, revokeObjectURL: URL.revokeObjectURL };
  Object.assign(URL, {
    createObjectURL: (blob: Blob) => `blob:copy-${created.push(blob)}`,
    revokeObjectURL: (url: string) => void revoked.push(url),
  });
  onTestFinished(() => void Object.assign(URL, original));
  return { created, revoked };
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status });
}

function details(title: string, body: string): Response {
  return json({ object: "session.github.pr_details", title, body });
}

function attachment(contentType: string): Response {
  return json({
    object: "session.github.pr_attachment",
    url: ASSET_URL,
    name: "shot.png",
    content_type: contentType,
  } satisfies PullRequestAttachment);
}

/** The title and description fed from the info cache, as the panel feeds them. */
function CachedDetails({ editable = true, attachments = true }) {
  const { data } = useQuery<PullRequestInfo>({
    queryKey: INFO_KEY,
    queryFn: () => new Promise(() => {}),
    enabled: false,
  });
  return (
    <>
      <PullRequestTitle
        conversationId="conv_1"
        prUrl={PR_URL}
        title={data?.pr?.title ?? ""}
        editable={editable}
      />
      <PullRequestDescription
        conversationId="conv_1"
        prUrl={PR_URL}
        body={data?.pr?.body}
        editable={editable}
        attachments={attachments}
      />
    </>
  );
}

function renderDetails(
  props: { editable?: boolean; attachments?: boolean; pageV2?: boolean; body?: string } = {},
) {
  const { pageV2 = false, body = "Old body", ...detailsProps } = props;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData<PullRequestInfo>(INFO_KEY, {
    object: "session.github.info",
    available: true,
    selected_pr_url: PR_URL,
    pr: {
      number: 7,
      title: "Old title",
      state: "OPEN",
      url: PR_URL,
      is_draft: false,
      author: "dev",
      base_ref: "main",
      head_ref: "details",
      checks: { passing: 0, failing: 0, pending: 0, total: 0, runs: [] },
      body,
    },
  });
  const cachedDetails = <CachedDetails {...detailsProps} />;
  const view = render(
    <QueryClientProvider client={client}>
      {pageV2 ? (
        <TooltipProvider>
          <PullRequestImageScope prUrl={PR_URL}>{cachedDetails}</PullRequestImageScope>
        </TooltipProvider>
      ) : (
        cachedDetails
      )}
    </QueryClientProvider>,
  );
  return { client, view };
}

function editor(): HTMLTextAreaElement {
  return screen.getByRole("textbox", { name: "Pull request description" }) as HTMLTextAreaElement;
}

it("renames the PR and shows the title GitHub reports", async () => {
  const { edits } = stubFetch();
  const { client } = renderDetails();

  fireEvent.click(screen.getByRole("button", { name: "Edit title" }));
  const input = screen.getByRole("textbox", { name: "Pull request title" });
  expect(input).toHaveValue("Old title");
  fireEvent.change(input, { target: { value: "  New title " } });
  fireEvent.submit(input.closest("form")!);

  await waitFor(() => expect(edits).toHaveLength(1));
  expect(edits[0].body).toEqual({ pr_url: PR_URL, title: "New title" });
  expect(screen.getByRole("button", { name: /Saving/ })).toBeDisabled();

  await act(async () => edits[0].respond(details("New title", "Old body")));

  expect(await screen.findByRole("heading", { name: "New title" })).toBeInTheDocument();
  expect(client.getQueryData<PullRequestInfo>(INFO_KEY)?.pr?.title).toBe("New title");
});

it("keeps the title draft and shows GitHub's refusal", async () => {
  const { edits } = stubFetch();
  renderDetails();

  fireEvent.click(screen.getByRole("button", { name: "Edit title" }));
  const input = screen.getByRole("textbox", { name: "Pull request title" });
  fireEvent.change(input, { target: { value: "Renamed" } });
  fireEvent.submit(input.closest("form")!);
  await waitFor(() => expect(edits).toHaveLength(1));
  await act(async () =>
    edits[0].respond(
      json({ detail: "The GitHub account on the host cannot edit this pull request." }, 400),
    ),
  );

  expect(await screen.findByRole("alert")).toHaveTextContent("cannot edit this pull request");
  expect(screen.getByRole("textbox", { name: "Pull request title" })).toHaveValue("Renamed");

  fireEvent.keyDown(screen.getByRole("textbox", { name: "Pull request title" }), { key: "Escape" });
  expect(screen.getByRole("heading", { name: "Old title" })).toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("an unchanged title closes without asking GitHub", () => {
  const { edits } = stubFetch();
  renderDetails();

  fireEvent.click(screen.getByRole("button", { name: "Edit title" }));
  fireEvent.submit(screen.getByRole("textbox", { name: "Pull request title" }).closest("form")!);

  expect(screen.getByRole("heading", { name: "Old title" })).toBeInTheDocument();
  expect(edits).toHaveLength(0);
});

it("read-only viewers get no edit controls", () => {
  stubFetch();
  renderDetails({ editable: false });

  expect(screen.queryByRole("button", { name: "Edit title" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Edit description" })).not.toBeInTheDocument();
  expect(screen.getByText("Old body")).toBeInTheDocument();
});

it("saves the description verbatim and closes the editor", async () => {
  const { edits } = stubFetch();
  const { client } = renderDetails();

  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  expect(editor()).toHaveValue("Old body");
  fireEvent.change(editor(), { target: { value: "## Summary\n<!-- kept -->\n" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));

  await waitFor(() => expect(edits).toHaveLength(1));
  expect(edits[0].body).toEqual({ pr_url: PR_URL, body: "## Summary\n<!-- kept -->\n" });
  await act(async () => edits[0].respond(details("Old title", "New body")));

  expect(await screen.findByText("New body")).toBeInTheDocument();
  expect(screen.queryByText("Old body")).not.toBeInTheDocument();
  expect(client.getQueryData<PullRequestInfo>(INFO_KEY)?.pr?.body).toBe("New body");
  expect(
    screen.queryByRole("textbox", { name: "Pull request description" }),
  ).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Edit description" })).toBeInTheDocument();
});

it("scrolls the opened editor into view, where scrolling returns a Promise", () => {
  stubFetch();
  // jsdom has no scrollIntoView; newer browsers' resolves a Promise.
  const scrollIntoView = vi.fn(() => Promise.resolve());
  Object.assign(Element.prototype, { scrollIntoView });
  onTestFinished(() => void delete (Element.prototype as Partial<Element>).scrollIntoView);
  const { view } = renderDetails();

  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  expect(scrollIntoView).toHaveBeenCalledWith({ block: "nearest" });
  view.unmount();
});

it("keeps the description draft when the Summary tab unmounts", () => {
  stubFetch();
  const { view } = renderDetails();

  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  fireEvent.change(editor(), { target: { value: "Half-written" } });
  const tree = (
    <QueryClientProvider client={new QueryClient()}>
      <PullRequestDescription
        conversationId="conv_1"
        prUrl={PR_URL}
        body="Old body"
        editable
        attachments
      />
    </QueryClientProvider>
  );
  view.unmount();
  render(tree);

  expect(editor()).toHaveValue("Half-written");
});

it("asks before discarding description changes", () => {
  stubFetch();
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
  renderDetails();

  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  fireEvent.change(editor(), { target: { value: "Changed" } });
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(editor()).toHaveValue("Changed");
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

  expect(confirm).toHaveBeenCalledTimes(2);
  expect(
    screen.queryByRole("textbox", { name: "Pull request description" }),
  ).not.toBeInTheDocument();
  expect(screen.getByText("Old body")).toBeInTheDocument();
});

it("uploads a pasted image at the caret and embeds GitHub's URL", async () => {
  const { uploads } = stubFetch();
  renderDetails();

  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  fireEvent.change(editor(), { target: { value: "Before After" } });
  editor().setSelectionRange(7, 7);
  fireEvent.select(editor());
  const image = new File(["png"], "login error.png", { type: "image/png" });
  fireEvent.paste(editor(), { clipboardData: { files: [image] } });

  expect(editor()).toHaveValue("Before \n![Uploading login error.png…](#upload-1)\nAfter");
  expect(screen.getByRole("status")).toHaveTextContent("Uploading 1 file…");
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  await waitFor(() => expect(uploads).toHaveLength(1));
  expect(uploads[0].body.get("pr_url")).toBe(PR_URL);
  expect((uploads[0].body.get("file") as File).name).toBe("login error.png");

  await act(async () => uploads[0].respond(attachment("image/png")));

  await waitFor(() => expect(editor()).toHaveValue(`Before \n![login error](${ASSET_URL})\nAfter`));
  expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
});

it("an upload from a discarded draft leaves the reopened draft alone", async () => {
  const { uploads } = stubFetch();
  vi.spyOn(window, "confirm").mockReturnValue(true);
  renderDetails();
  const screenshot = () => new File(["png"], "image.png", { type: "image/png" });

  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  fireEvent.change(editor(), { target: { value: "" } });
  fireEvent.paste(editor(), { clipboardData: { files: [screenshot()] } });
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  fireEvent.change(editor(), { target: { value: "" } });
  fireEvent.paste(editor(), { clipboardData: { files: [screenshot()] } });
  await waitFor(() => expect(uploads).toHaveLength(2));
  const pending = "![Uploading image.png…](#upload-2)";
  expect(editor()).toHaveValue(pending);

  await act(async () => uploads[0].respond(json({ detail: "The discarded upload failed" }, 400)));
  expect(editor()).toHaveValue(pending);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

  await act(async () => uploads[1].respond(attachment("image/png")));
  await waitFor(() => expect(editor()).toHaveValue(`![image](${ASSET_URL})`));
  expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
});

it("an upload lands in its draft after the editor remounts", async () => {
  const { uploads } = stubFetch();
  const { view } = renderDetails();

  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  fireEvent.change(editor(), { target: { value: "" } });
  fireEvent.paste(editor(), {
    clipboardData: { files: [new File(["png"], "image.png", { type: "image/png" })] },
  });
  await waitFor(() => expect(uploads).toHaveLength(1));
  view.unmount();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <PullRequestDescription
        conversationId="conv_1"
        prUrl={PR_URL}
        body="Old body"
        editable
        attachments
      />
    </QueryClientProvider>,
  );
  fireEvent.paste(editor(), {
    clipboardData: { files: [new File(["png"], "image.png", { type: "image/png" })] },
  });
  expect(editor()).toHaveValue(
    "![Uploading image.png…](#upload-1)\n![Uploading image.png…](#upload-2)",
  );

  await act(async () => uploads[0].respond(attachment("image/png")));
  await waitFor(() =>
    expect(editor()).toHaveValue(`![image](${ASSET_URL})\n![Uploading image.png…](#upload-2)`),
  );
});

it("shows this tab's uploads from local copies, before and after saving", async () => {
  const { uploads } = stubFetch();
  const copies = stubObjectUrls();
  renderDetails();

  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  fireEvent.change(editor(), { target: { value: "" } });
  const image = new File(["png"], "shot.png", { type: "image/png" });
  fireEvent.paste(editor(), { clipboardData: { files: [image] } });
  await waitFor(() => expect(uploads).toHaveLength(1));
  await act(async () => uploads[0].respond(attachment("image/png")));
  await waitFor(() => expect(editor()).toHaveValue(`![shot](${ASSET_URL})`));
  fireEvent.mouseDown(screen.getByRole("tab", { name: "Preview" }));

  expect(await screen.findByRole("img", { name: "shot" })).toHaveAttribute("src", "blob:copy-1");
  // The copy is the upload retyped as its allowlisted raster type.
  expect(copies.created).toHaveLength(1);
  expect(copies.created[0]).toHaveProperty("type", "image/png");
  expect(await copies.created[0]!.text()).toBe("png");

  // A saved body names the same URL, which GitHub serves only some seconds later.
  vi.spyOn(window, "confirm").mockReturnValue(true);
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  cleanup();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <PullRequestDescription
        conversationId="conv_1"
        prUrl={PR_URL}
        body={`![shot](${ASSET_URL})`}
        editable
        attachments
      />
    </QueryClientProvider>,
  );
  const saved = await screen.findByRole("img", { name: "shot" });
  expect(saved).toHaveAttribute("src", "blob:copy-1");
  expect(saved).toHaveAttribute("referrerpolicy", "no-referrer");
  expect(copies.revoked).toEqual([]);
});

it("keeps copies of videos and images, but no other files or unpreviewable images, and drops the oldest past the cap", async () => {
  const copies = stubObjectUrls();
  await rememberUploadedImage(
    `${ASSET_URL}-text`,
    new File(["x"], "notes.txt", { type: "text/plain" }),
  );
  await rememberUploadedImage(
    `${ASSET_URL}-heic`,
    new File(["x"], "a.heic", { type: "image/heic" }),
  );
  expect(copies.created).toEqual([]);

  const video = new File(["mp4"], "demo.mp4", { type: "video/mp4" });
  await rememberUploadedImage(`${ASSET_URL}-video`, video);
  expect(copies.created[0]).toBe(video);

  // One at a time, so the copies are made, and evicted, in order: the video is the oldest.
  for (let index = 0; index <= 50; index += 1) {
    // oxlint-disable-next-line no-await-in-loop
    await rememberUploadedImage(
      `${ASSET_URL}-${index}`,
      new File(["png"], "a.png", { type: "image/png" }),
    );
  }
  // The video and the first image are the oldest, so they go first.
  expect(copies.revoked).toEqual(["blob:copy-1", "blob:copy-2"]);
});

it("falls back to GitHub, and says so when GitHub can't serve the image", () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <PullRequestDescription
        conversationId="conv_1"
        prUrl={PR_URL}
        body={`![other](${ASSET_URL})`}
        editable={false}
        attachments
      />
    </QueryClientProvider>,
  );
  const image = screen.getByRole("img", { name: "other" });
  expect(image).toHaveAttribute("src", ASSET_URL);

  fireEvent.error(image);
  expect(screen.getByText("Image not available")).toBeInTheDocument();
});

it("plays a bare attachment URL as a video, and links to it when it won't play", async () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <PullRequestDescription
        conversationId="conv_1"
        prUrl={PR_URL}
        body={`Demo:\n\n${ASSET_URL}`}
        editable={false}
        attachments
      />
    </QueryClientProvider>,
  );
  await screen.findByText("Demo:");
  const video = document.querySelector("video");
  expect(video).toHaveAttribute("src", ASSET_URL);
  expect(video).toHaveAttribute("controls");
  expect(screen.queryByRole("link", { name: ASSET_URL })).not.toBeInTheDocument();

  fireEvent.error(video!);
  expect(screen.getByRole("link", { name: ASSET_URL })).toHaveAttribute("href", ASSET_URL);
  expect(document.querySelector("video")).toBeNull();
});

it("previews an uploaded video from its local copy", async () => {
  const { uploads } = stubFetch();
  const copies = stubObjectUrls();
  renderDetails();

  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  fireEvent.change(editor(), { target: { value: "" } });
  const video = new File(["mp4"], "demo.mp4", { type: "video/mp4" });
  fireEvent.paste(editor(), { clipboardData: { files: [video] } });
  await waitFor(() => expect(uploads).toHaveLength(1));
  await act(async () => uploads[0].respond(attachment("video/mp4")));
  await waitFor(() => expect(editor()).toHaveValue(ASSET_URL));
  fireEvent.mouseDown(screen.getByRole("tab", { name: "Preview" }));

  await waitFor(() =>
    expect(document.querySelector("video")).toHaveAttribute("src", "blob:copy-1"),
  );
  expect(copies.created).toEqual([video]);
});

it("puts an uploaded video on its own line and drops a failed upload", async () => {
  const { uploads } = stubFetch();
  stubObjectUrls();
  renderDetails();

  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  fireEvent.change(editor(), { target: { value: "" } });
  const video = new File(["mp4"], "demo.mp4", { type: "video/mp4" });
  const image = new File(["png"], "shot.png", { type: "image/png" });
  fireEvent.drop(editor(), { dataTransfer: { files: [video, image], types: ["Files"] } });

  await waitFor(() => expect(uploads).toHaveLength(2));
  expect(screen.getByRole("status")).toHaveTextContent("Uploading 2 files…");
  await act(async () => uploads[0].respond(attachment("video/mp4")));
  await act(async () =>
    uploads[1].respond(json({ detail: "The GitHub account on the host needs push access" }, 400)),
  );

  await waitFor(() => expect(editor()).toHaveValue(`${ASSET_URL}\n`));
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Couldn’t attach shot.png: The GitHub account",
  );
});

it("rejects other files and leaves text pastes alone", () => {
  const { uploads } = stubFetch();
  renderDetails();

  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  const pdf = new File(["%PDF"], "spec.pdf", { type: "application/pdf" });
  fireEvent.paste(editor(), { clipboardData: { files: [pdf] } });
  expect(screen.getByRole("alert")).toHaveTextContent("Only images and videos can be attached.");

  const textPaste = fireEvent.paste(editor(), { clipboardData: { files: [] } });
  expect(textPaste).toBe(true);
  expect(uploads).toHaveLength(0);
  expect(editor()).toHaveValue("Old body");
});

it("refuses files over the size limits without uploading them", () => {
  const { uploads } = stubFetch();
  renderDetails();
  const sized = (name: string, type: string, mb: number) => {
    const file = new File(["x"], name, { type });
    Object.defineProperty(file, "size", { value: mb * 1024 * 1024 + 1 });
    return file;
  };

  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  fireEvent.paste(editor(), { clipboardData: { files: [sized("big.png", "image/png", 10)] } });
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Couldn’t attach big.png: an image can be at most 10 MB.",
  );
  fireEvent.paste(editor(), { clipboardData: { files: [sized("big.mp4", "video/mp4", 70)] } });
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Couldn’t attach big.mp4: a video can be at most 70 MB.",
  );

  expect(uploads).toHaveLength(0);
  expect(editor()).toHaveValue("Old body");
});

it("offers no uploads where the provider can't take them", () => {
  const { uploads } = stubFetch();
  renderDetails({ attachments: false });

  fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
  const image = new File(["png"], "shot.png", { type: "image/png" });
  const pasted = fireEvent.paste(editor(), { clipboardData: { files: [image] } });

  expect(pasted).toBe(true);
  expect(uploads).toHaveLength(0);
  expect(screen.queryByRole("button", { name: "Attach images or videos" })).not.toBeInTheDocument();
});

it("embeds images with their name as alt text and videos as bare URLs", () => {
  const image = {
    object: "session.github.pr_attachment",
    url: ASSET_URL,
    name: "a.png",
    content_type: "image/png",
  } as const;
  expect(attachmentMarkdown(image, "Screen [1].png")).toBe(`![Screen 1](${ASSET_URL})`);
  expect(attachmentMarkdown(image, "")).toBe(`![image](${ASSET_URL})`);
  expect(attachmentMarkdown({ ...image, content_type: "video/quicktime" }, "clip.mov")).toBe(
    ASSET_URL,
  );
});

it.each([
  ["", 0, 0, "X", 1],
  ["ab", 1, 1, "a\nX\nb", 4],
  ["a\nb", 2, 2, "a\nX\nb", 4],
  ["ab", 2, 2, "ab\nX", 4],
  ["a word b", 2, 6, "a \nX\n b", 5],
])("puts an attachment on its own line in %j at %i–%i", (body, start, end, expected, caret) => {
  expect(insertOnOwnLine(body, "X", start, end)).toEqual({ body: expected, caret });
});

function mountCommentComposer(
  client: QueryClient,
  prUrl = PR_URL,
  onPosted?: (comment: PullRequestComment) => void,
) {
  return render(
    <QueryClientProvider client={client}>
      <PullRequestCommentComposer
        conversationId="conv_1"
        prUrl={prUrl}
        account="octocat"
        onPosted={onPosted}
      />
    </QueryClientProvider>,
  );
}

function inlineReviewThread(): ReviewThread {
  return {
    id: "thread-1",
    path: "app.py",
    side: "RIGHT",
    line: 2,
    start_line: 2,
    subject_type: "LINE",
    resolved: false,
    outdated: false,
    can_reply: true,
    diff_hunk: "",
    comments: {
      data: [{ id: "root", author: "reviewer", body: "Why?", created_at: null, url: null }],
      has_more: false,
      next_cursor: null,
    },
  };
}

it("shows no empty link for a review comment whose time can't be read", () => {
  stubFetch();
  const thread = inlineReviewThread();
  const comment = { ...thread.comments.data[0]!, url: `${PR_URL}#discussion_r1` };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <PullRequestReviewThread
        thread={{ ...thread, comments: { ...thread.comments, data: [comment] } }}
        context={{
          conversationId: "conv_1",
          prUrl: PR_URL,
          account: "octocat",
          canReply: true,
          loadComments: vi.fn(),
          loadingComments: null,
        }}
      />
    </QueryClientProvider>,
  );
  expect(screen.getByText("Why?")).toBeVisible();
  expect(document.querySelector(`a[href="${PR_URL}#discussion_r1"]`)).toBeNull();
});

it("renders suggestions as replacement diffs while keeping ordinary Markdown and code", async () => {
  const thread = inlineReviewThread();
  const fileDiff = parsePatchFiles(
    "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n context\n-old\n+current\n",
  )[0].files[0];
  const body = [
    "**Explanation** with `suggestion` as inline code.",
    "```suggestion\nfirst\n<script>literal()</script>\n```",
    "```suggestion\n```",
    "````text\n```suggestion\nthis is ordinary code\n```\n````",
  ].join("\n\n");
  const view = render(<PullRequestReviewBody body={body} thread={thread} fileDiff={fileDiff} />);
  const suggestions = await screen.findAllByRole("region", { name: "Suggested change" });
  expect(suggestions).toHaveLength(2);
  const diffRoot = suggestions[0].querySelector("diffs-container")!.shadowRoot!;
  await waitFor(() => expect(diffRoot.querySelectorAll("[data-line]")).toHaveLength(3));
  // Suggestions paint the palette's solved tints and line numbers, like every other diff.
  const shadowCss = [...diffRoot.querySelectorAll("style")].map((style) => style.textContent);
  expect(shadowCss.join("\n")).toContain("var(--diff-line-mix");
  expect(shadowCss.join("\n")).toContain("--diffs-fg-number-override: var(--diff-number-text)");
  expect(
    [...diffRoot.querySelectorAll("[data-line]")].map((row) => [
      row.getAttribute("data-line"),
      row.getAttribute("data-line-type"),
      row.textContent,
    ]),
  ).toEqual([
    ["2", "change-deletion", "current"],
    ["2", "change-addition", "first"],
    ["3", "change-addition", "<script>literal()</script>"],
  ]);
  const emptyRoot = suggestions[1].querySelector("diffs-container")!.shadowRoot!;
  expect(emptyRoot.querySelectorAll("[data-line]")).toHaveLength(1);
  expect(emptyRoot.querySelector('[data-line-type="change-addition"]')).toBeNull();
  expect(diffRoot.querySelector("script")).toBeNull();
  expect(screen.getByText("Explanation")).toHaveAttribute("data-streamdown", "strong");
  expect(screen.getAllByRole("button", { name: "Copy Code" })).toHaveLength(1);
  expect(view.container.querySelector(".chat-code-block")).toHaveTextContent(
    "this is ordinary code",
  );

  view.rerender(<PullRequestReviewBody body={body} thread={thread} />);
  expect(screen.getAllByText("Original lines are unavailable for comparison.")).toHaveLength(2);
  expect(view.container.querySelectorAll("diffs-container")).toHaveLength(0);
  expect(
    screen.getByText("first\n<script>literal()</script>", { normalizer: (text) => text }),
  ).toBeVisible();
});

it.each(["unmount", "rerender"])(
  "keeps an inline reply with its thread across %s",
  async (switchMode) => {
    const { edits } = stubFetch();
    const client = new QueryClient();
    const thread = inlineReviewThread();
    const page = {
      data: [thread, { ...thread, id: "untouched" }],
      has_more: false,
      next_cursor: null,
      head_sha: "head",
      base_sha: "base",
    };
    client.setQueryData(INFO_KEY, {
      selected_pr_url: PR_URL,
      pr: { comments: [] },
    });
    const threadKey = ["pr-page-github-review-threads", "conv_1", PR_URL, "octocat", "base:head"];
    client.setQueryData(threadKey, page);
    const tree = (prUrl: string, current: ReviewThread) => (
      <QueryClientProvider client={client}>
        <PullRequestReviewThread
          thread={current}
          context={{
            conversationId: "conv_1",
            prUrl,
            account: "octocat",
            canReply: true,
            loadComments: vi.fn(),
            loadingComments: null,
          }}
        />
      </QueryClientProvider>
    );
    const mount = (prUrl: string, current: ReviewThread) => render(tree(prUrl, current));
    const first = mount(PR_URL, thread);
    expect(screen.getByRole("button", { expanded: true })).toHaveTextContent("New line 2");
    expect(screen.getByRole("button", { expanded: true })).not.toHaveTextContent("2–2");
    expect(screen.queryByRole("button", { name: "Reply…" })).not.toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "Write" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Reply" })).not.toBeInTheDocument();
    fireEvent.focus(screen.getByRole("textbox"));
    expect(screen.getByRole("textbox")).toHaveFocus();
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "**Because**" } });
    await waitFor(() => expect(screen.getByRole("textbox")).toHaveValue("**Because**"));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("tab", { name: "Write" })).not.toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveValue("**Because**");
    expect(screen.getByRole("textbox").closest("form")).toHaveFocus();
    fireEvent.focus(screen.getByRole("textbox"));
    expect(screen.getByRole("textbox")).toHaveFocus();
    expect(screen.getByRole("textbox")).toHaveValue("**Because**");
    fireEvent.click(screen.getByRole("button", { expanded: true }));
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { expanded: false }));
    expect(screen.getByRole("textbox")).toHaveValue("**Because**");
    first.unmount();
    const restored = mount(PR_URL, thread);
    expect(screen.getByRole("textbox")).toHaveValue("**Because**");
    fireEvent.submit(screen.getByRole("textbox").closest("form")!);
    fireEvent.submit(screen.getByRole("textbox").closest("form")!);
    await waitFor(() => expect(edits).toHaveLength(1));
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(edits[0].body).toEqual({ pr_url: PR_URL, body: "**Because**" });
    if (switchMode === "unmount") {
      restored.unmount();
      mount("other-pr", { ...thread, id: "thread-2" });
    } else {
      restored.rerender(tree("other-pr", { ...thread, id: "thread-2" }));
    }
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "Other draft" } });
    await waitFor(() => expect(screen.getByRole("textbox")).toHaveValue("Other draft"));
    const comment = {
      id: "reply",
      author: "octocat",
      body: "**Because**",
      created_at: "2026-10-28",
      url: PR_URL + "#discussion_r99",
    };
    await act(async () => edits[0].respond(json({ thread_id: thread.id, comment })));
    expect(screen.getByRole("textbox")).toHaveValue("Other draft");
    // GitHub's answer is written into no read: the thread's conversation is read again.
    const info = client.getQueryData<PullRequestInfo>(INFO_KEY)!;
    const updated = client.getQueryData<typeof page>(threadKey)!;
    expect(updated.data.map((current) => current.comments.data.map(({ id }) => id))).toEqual([
      ["root"],
      ["root"],
    ]);
    expect(info.pr!.comments).toEqual([]);
    expect(client.getQueryState(threadKey)?.isInvalidated).toBe(true);
  },
);

it("posts a comment once, keeps the draft through unmount, and updates only its PR", async () => {
  const { edits } = stubFetch();
  const { client, view } = renderDetails();
  view.unmount();
  const otherKey = ["pr-page-github-info", "conv_1", "other"];
  client.setQueryData(otherKey, {
    ...client.getQueryData<PullRequestInfo>(INFO_KEY),
    selected_pr_url: "other",
  });
  const composer = mountCommentComposer(client);
  const textbox = screen.getByRole("textbox", { name: "New PR comment" });
  const body = "  **Thanks**\n`literal`";
  fireEvent.change(textbox, { target: { value: body } });
  fireEvent.submit(textbox.closest("form")!);
  fireEvent.submit(textbox.closest("form")!);
  await waitFor(() => expect(edits).toHaveLength(1));
  expect(edits[0].body).toEqual({ pr_url: PR_URL, body });
  expect(screen.getByRole("button", { name: "Posting…" })).toBeDisabled();
  composer.unmount();
  const other = mountCommentComposer(client, "other");
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Other draft" } });
  await waitFor(() => expect(screen.getByRole("textbox")).toHaveValue("Other draft"));
  const comment = {
    author: "octocat",
    body,
    created_at: "2026-10-26T12:00:00Z",
    url: PR_URL + "#issuecomment-99",
  };
  // A poll can observe the new comment before its POST response reaches the UI.
  client.setQueryData<PullRequestInfo>(INFO_KEY, (info) =>
    info?.pr ? { ...info, pr: { ...info.pr, comments: [comment] } } : info,
  );
  await act(async () => edits[0].respond(json({ comment })));
  expect(screen.getByRole("textbox")).toHaveValue("Other draft");
  expect(client.getQueryData<PullRequestInfo>(INFO_KEY)?.pr?.comments).toEqual([comment]);
  expect(client.getQueryData<PullRequestInfo>(otherKey)?.pr?.comments).toBeUndefined();
  other.unmount();
  mountCommentComposer(client);
  expect(screen.getByRole("textbox")).toHaveValue("");
});

it("tells its listener of a posted comment as its PR is read again, even after it unmounts", async () => {
  const { edits } = stubFetch();
  const { client, view } = renderDetails();
  view.unmount();
  const onPosted = vi.fn();
  const composer = mountCommentComposer(client, PR_URL, onPosted);
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Ship it" } });
  await waitFor(() => expect(screen.getByRole("button", { name: "Post comment" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
  await waitFor(() => expect(edits).toHaveLength(1));
  composer.unmount();
  const comment = {
    author: "octocat",
    body: "Ship it",
    created_at: "2026-10-26T12:00:00Z",
    url: PR_URL + "#issuecomment-7",
  };
  await act(async () => edits[0].respond(json({ comment })));
  await waitFor(() => expect(onPosted).toHaveBeenCalledExactlyOnceWith(comment));
  // The answer goes into no cache: the PR's info is read again and brings it.
  expect(client.getQueryData<PullRequestInfo>(INFO_KEY)?.pr?.comments ?? []).toEqual([]);
  expect(client.getQueryState(INFO_KEY)?.isInvalidated).toBe(true);
});

it("doesn't tell its listener of a comment that failed to post", async () => {
  const { edits } = stubFetch();
  const onPosted = vi.fn();
  mountCommentComposer(new QueryClient(), PR_URL, onPosted);
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Ship it" } });
  await waitFor(() => expect(screen.getByRole("button", { name: "Post comment" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
  await waitFor(() => expect(edits).toHaveLength(1));
  await act(async () => edits[0].respond(json({ detail: "Validation failed" }, 422)));
  await screen.findByRole("alert");
  expect(onPosted).not.toHaveBeenCalled();
});

it.each([
  [400, "A comment cannot be empty", false],
  [403, "Permission denied", false],
  [404, "Not found", false],
  [422, "Validation failed", false],
  [502, "Connection lost", true],
  [500, "Internal error", true],
  [400, "Could not confirm comment posting. Check GitHub before retrying.", true],
  [400, "GitHub authentication timed out. Your comment was not sent.", false],
  [503, "Runner unavailable", false],
  [null, "Failed to fetch", true],
])(
  "retains drafts after %s errors without retrying or misleading hints",
  async (status, message, uncertain) => {
    const { edits } = stubFetch();
    const client = new QueryClient({ defaultOptions: { mutations: { retry: 3 } } });
    const composer = mountCommentComposer(client);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "Please check this" } });
    await waitFor(() => expect(screen.getByRole("button", { name: "Post comment" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
    await waitFor(() => expect(edits).toHaveLength(1));
    await act(async () => {
      if (status === null) edits[0].reject(new TypeError(message));
      else
        edits[0].respond(
          json(
            status === 503
              ? { error: { code: "runner_unavailable", message } }
              : { detail: message },
            status,
          ),
        );
    });
    const alert = await screen.findByRole("alert");
    expect((alert.textContent?.match(/Check GitHub before retrying/g) ?? []).length).toBe(
      uncertain ? 1 : 0,
    );
    composer.unmount();
    mountCommentComposer(client);
    expect(screen.getByRole("textbox")).toHaveValue("Please check this");
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(edits).toHaveLength(1);
  },
);

it("blocks blank and oversized comments and previews Markdown", async () => {
  const { edits } = stubFetch();
  mountCommentComposer(new QueryClient());
  expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
  fireEvent.change(screen.getByRole("textbox"), { target: { value: " \n" } });
  expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "x".repeat(65537) } });
  expect(await screen.findByRole("alert")).toHaveTextContent("65536");
  expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
  const draft = `**Ready for review**\n![Screenshot](${ASSET_URL})`;
  fireEvent.change(screen.getByRole("textbox"), { target: { value: draft } });
  await waitFor(() => expect(screen.getByRole("textbox")).toHaveValue(draft));
  fireEvent.mouseDown(screen.getByRole("tab", { name: "Preview" }), { button: 0, ctrlKey: false });
  expect(await screen.findByText("Ready for review")).toBeInTheDocument();
  expect(await screen.findByRole("img", { name: "Screenshot" })).toHaveAttribute("src", ASSET_URL);
  expect(edits).toHaveLength(0);
});

it("accepts a comment at the Unicode code-point limit and blocks the next character", async () => {
  const { edits } = stubFetch();
  mountCommentComposer(new QueryClient());
  const body = "😀".repeat(65536);
  fireEvent.change(screen.getByRole("textbox"), { target: { value: body + "😀" } });
  expect(await screen.findByRole("alert")).toHaveTextContent("65536");
  expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
  fireEvent.change(screen.getByRole("textbox"), { target: { value: body } });
  await waitFor(() => expect(screen.getByRole("button", { name: "Post comment" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
  await waitFor(() => expect(edits).toHaveLength(1));
  expect(edits[0].body).toEqual({ pr_url: PR_URL, body });
  await act(async () => edits[0].respond(json({ detail: "Rejected by test" }, 400)));
});

describe("on the new pull request page", () => {
  function composer(): HTMLTextAreaElement {
    return screen.getByRole("textbox", { name: "Pull request description" }) as HTMLTextAreaElement;
  }

  /** Type at the end, as a person would, leaving the caret after the text. */
  function typeAtEnd(text: string): void {
    const textarea = composer();
    const value = textarea.value + text;
    fireEvent.change(textarea, { target: { value } });
    textarea.setSelectionRange(value.length, value.length);
  }

  /** ⌘↵ in the composer; jsdom isn't a Mac, so the chord is Control+Enter. */
  function pressSave(): void {
    act(() => {
      composer().dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Enter",
          ctrlKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
    });
  }

  function attachFile(name: string): void {
    fireEvent.change(screen.getByTestId("markdown-composer-file-input"), {
      target: { files: [new File(["png"], name, { type: "image/png" })] },
    });
  }

  it("edits the Markdown source in a monospace textarea, and ⌘↵ saves exactly what was typed", async () => {
    const { edits } = stubFetch();
    renderDetails({ pageV2: true });
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    const textarea = composer();
    expect(textarea.tagName).toBe("TEXTAREA");
    expect(textarea).toHaveFocus();
    expect(textarea.className).toContain("font-mono");
    expect(screen.getByRole("toolbar", { name: "Formatting" })).toBeInTheDocument();
    typeAtEnd(" and more");
    textarea.setSelectionRange(0, 3);
    fireEvent.click(screen.getByRole("button", { name: "Bold" }));
    pressSave();
    await waitFor(() => expect(edits).toHaveLength(1));
    expect(edits[0].body).toEqual({ pr_url: PR_URL, body: "**Old** body and more" });
  });

  it("saves HTML and the body's CRLF line endings exactly when one line changes", async () => {
    const { edits } = stubFetch();
    const body =
      "Why it matters.\r\n\r\n<details>\r\n\r\nHidden *notes* with <kbd>⌘B</kbd>.\r\n\r\n</details>\r\n";
    renderDetails({ pageV2: true, body });
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    // A textarea reports every line break as LF.
    expect(composer().value).toBe(body.replace(/\r\n/g, "\n"));
    typeAtEnd("More.");
    pressSave();
    await waitFor(() => expect(edits).toHaveLength(1));
    expect(edits[0].body).toEqual({ pr_url: PR_URL, body: `${body}More.` });
  });

  it("closes without a request for an unchanged body, untouched or typed and put back", async () => {
    const { edits } = stubFetch();
    renderDetails({ pageV2: true, body: "one\r\ntwo\nthree" });
    const saveAndClose = async () => {
      pressSave();
      await waitFor(() =>
        expect(screen.queryByRole("toolbar", { name: "Formatting" })).not.toBeInTheDocument(),
      );
    };
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    await saveAndClose();
    // The textarea reads the mixed line endings as LF, which still matches the body.
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    typeAtEnd("!");
    fireEvent.change(composer(), { target: { value: "one\ntwo\nthree" } });
    await saveAndClose();
    expect(edits).toHaveLength(0);
  });

  it("previews the draft as the description renders, and goes back to the same textarea", () => {
    stubFetch();
    renderDetails({ pageV2: true });
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    const textarea = composer();
    typeAtEnd(" with **bold**");
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Preview" }));
    const preview = screen.getByRole("tabpanel", { name: "Preview" });
    expect(preview).toHaveTextContent("Old body with bold");
    expect(preview.textContent).not.toContain("**");
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Write" }));
    expect(composer()).toBe(textarea);
    expect(textarea.value).toBe("Old body with **bold**");
  });

  it("asks in a dialog before Esc discards changes, and keeps editing on request", async () => {
    stubFetch();
    renderDetails({ pageV2: true });
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    typeAtEnd(" draft");
    fireEvent.keyDown(composer(), { key: "Escape" });
    const dialog = await screen.findByRole("dialog", { name: "Discard your description changes?" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(composer().value).toBe("Old body draft");
    fireEvent.keyDown(composer(), { key: "Escape" });
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Discard" }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("toolbar", { name: "Formatting" })).not.toBeInTheDocument(),
    );
    expect(screen.getByText("Old body")).toBeInTheDocument();
  });

  it("keeps a save started from Preview: Esc can't discard it, and a failure keeps the text", async () => {
    const { edits } = stubFetch();
    renderDetails({ pageV2: true });
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    typeAtEnd(" pending");
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Preview" }));
    const preview = screen.getByRole("tabpanel", { name: "Preview" });
    act(() => {
      preview.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Enter",
          ctrlKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
    });
    await waitFor(() => expect(edits).toHaveLength(1));
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    fireEvent.keyDown(preview, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await act(async () => edits[0].respond(json({ detail: "Rejected by test" }, 400)));
    expect(await screen.findByText(/Rejected by test/)).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Write" }));
    expect(composer().value).toBe("Old body pending");
  });

  it("closes on Esc right away when nothing changed", async () => {
    stubFetch();
    renderDetails({ pageV2: true });
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    fireEvent.keyDown(composer(), { key: "Escape" });
    await waitFor(() =>
      expect(screen.queryByRole("toolbar", { name: "Formatting" })).not.toBeInTheDocument(),
    );
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("previews a fresh upload from its local copy, and saves its link", async () => {
    const { edits, uploads } = stubFetch();
    stubObjectUrls();
    renderDetails({ pageV2: true });
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    composer().setSelectionRange(8, 8);
    attachFile("shot.png");
    await waitFor(() => expect(uploads).toHaveLength(1));
    expect(composer().value).toBe("Old body![Uploading shot.png…](#upload-1)");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    // Text typed while the upload runs stays where it was typed.
    typeAtEnd(" typed");
    await act(async () => uploads[0].respond(attachment("image/png")));
    expect(composer().value).toBe(`Old body![shot](${ASSET_URL}) typed`);
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Preview" }));
    const image = await screen.findByRole("img", { name: "shot" });
    expect(image.getAttribute("src")).toMatch(/^blob:copy-/);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(edits).toHaveLength(1));
    expect(edits[0].body).toEqual({ pr_url: PR_URL, body: `Old body![shot](${ASSET_URL}) typed` });
  });

  it("lands an upload in the reopened editor after its first editor closed mid-upload", async () => {
    const { edits, uploads } = stubFetch();
    stubObjectUrls();
    const first = renderDetails({ pageV2: true });
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    composer().setSelectionRange(8, 8);
    attachFile("shot.png");
    await waitFor(() => expect(uploads).toHaveLength(1));
    typeAtEnd(" while uploading");
    // The pane closes while the upload runs, then the draft opens again in a new editor.
    first.view.unmount();
    renderDetails({ pageV2: true });
    expect(composer().value).toContain("while uploading");
    typeAtEnd(" and after");
    await act(async () => uploads[0].respond(attachment("image/png")));
    expect(composer().value).toBe(`Old body![shot](${ASSET_URL}) while uploading and after`);
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(edits).toHaveLength(1));
    expect(edits[0].body).toEqual({
      pr_url: PR_URL,
      body: `Old body![shot](${ASSET_URL}) while uploading and after`,
    });
  });

  it("keeps a discarded draft's late upload out of the draft opened next", async () => {
    const { uploads } = stubFetch();
    stubObjectUrls();
    renderDetails({ pageV2: true });
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    composer().setSelectionRange(8, 8);
    attachFile("late.png");
    await waitFor(() => expect(uploads).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Discard" }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("toolbar", { name: "Formatting" })).not.toBeInTheDocument(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    typeAtEnd(" fresh");
    await act(async () => uploads[0].respond(attachment("image/png")));
    expect(composer().value).toBe("Old body fresh");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });
});
