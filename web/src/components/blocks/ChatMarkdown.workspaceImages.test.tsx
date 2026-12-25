import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { ImageLightboxProvider } from "@/components/ImageLightbox";
import { FileViewerContext } from "@/shell/FileViewerContext";
import type { FileContentResponse } from "@/hooks/useFileContent";
import type * as workspaceFiles from "@/hooks/useWorkspaceChangedFiles";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { SLICE_KEY_PARAM } from "@/lib/routingKey";
import { captureDownloads } from "@/test/downloadTestHelpers";
import { BlockRenderer } from "./BlockRenderer";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";

const { workspaceEnvironment } = vi.hoisted(() => ({ workspaceEnvironment: vi.fn() }));
vi.mock("@/hooks/useWorkspaceChangedFiles", async (original) => ({
  ...(await original<typeof workspaceFiles>()),
  useWorkspaceEnvironment: (id: string | undefined) => workspaceEnvironment(id),
}));

const fetchMock = vi.fn();
const createObjectURL = vi.fn();
const revokeObjectURL = vi.fn();
const ORIGINAL_CREATE = URL.createObjectURL;
const ORIGINAL_REVOKE = URL.revokeObjectURL;
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;
const MAX_ENCODED_LENGTH = Math.ceil(MAX_IMAGE_BYTES / 3) * 4;
const VIEWER = {
  openFile: vi.fn(),
  openGithubTab: vi.fn(),
  isChangedPath: () => false,
  conversationId: "session-main" as string | undefined,
  workspaceRoot: "/workspace/project" as string | null,
  workspaceHome: "/home/user",
};
const PNG: FileContentResponse = {
  object: "session.environment.filesystem.file_content",
  path: "shot.png",
  content_type: "image/png",
  encoding: "base64",
  content: "iVBORw0KGgo=",
  bytes: 8,
};

function imageResponse(
  data: Partial<FileContentResponse> = {},
  acknowledged: boolean | "family" = true,
) {
  const scope = acknowledged === true ? "workspace" : acknowledged;
  return new Response(JSON.stringify({ ...PNG, ...data }), {
    headers: scope ? { "X-Omnigent-File-Scope": scope } : {},
  });
}

/** Hold the next file read open; the returned call answers it and lets the UI settle. */
function deferFileRead() {
  let finishRequest!: (response: Response) => void;
  const request = new Promise<Response>((resolve) => {
    finishRequest = resolve;
  });
  fetchMock.mockReturnValue(request);
  return async (response: Response) => {
    await act(async () => {
      finishRequest(response);
      await request;
    });
  };
}

beforeEach(() => {
  fetchMock.mockReset().mockImplementation(() => Promise.resolve(imageResponse()));
  createObjectURL
    .mockReset()
    .mockImplementation(() => `blob:workspace-image-${createObjectURL.mock.calls.length}`);
  revokeObjectURL.mockReset();
  workspaceEnvironment.mockReset().mockReturnValue({ data: undefined });
  vi.stubGlobal("fetch", fetchMock);
  URL.createObjectURL = createObjectURL;
  URL.revokeObjectURL = revokeObjectURL;
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  delete window.__OMNIGENT_BASE_PATH__;
  delete window.__OMNIGENT_API_BASE_PATH__;
  URL.createObjectURL = ORIGINAL_CREATE;
  URL.revokeObjectURL = ORIGINAL_REVOKE;
  vi.unstubAllGlobals();
});

function renderMarkdown(
  markdown: string,
  options: {
    viewer?: typeof VIEWER;
    scopedId?: string;
    enabled?: boolean;
    streaming?: boolean;
    familyReads?: boolean;
  } = {},
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const info = {
    ...FALLBACK_SERVER_INFO,
    features: { family_relative_file_reads: options.familyReads ?? true },
  };
  const element = (text: string, viewer = options.viewer ?? VIEWER) => (
    <CapabilitiesProvider info={info}>
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={viewer}>
          <ConversationScopeContext.Provider value={options.scopedId ?? null}>
            <ImageLightboxProvider>
              {options.enabled === false ? (
                <FilePathAwareMessageResponse mode="static">{text}</FilePathAwareMessageResponse>
              ) : (
                <BlockRenderer
                  items={[{ kind: "text", itemId: "reply", text, final: !options.streaming }]}
                  sessionStatus={options.streaming ? "running" : "idle"}
                  isLastAssistant
                />
              )}
            </ImageLightboxProvider>
          </ConversationScopeContext.Provider>
        </FileViewerContext.Provider>
      </QueryClientProvider>
    </CapabilitiesProvider>
  );
  const result = render(element(markdown));
  return {
    ...result,
    client,
    update: (text: string, viewer = VIEWER) => result.rerender(element(text, viewer)),
  };
}

describe("assistant workspace markdown images", () => {
  it("keys project images but leaves Markdown links unkeyed", async () => {
    window.__OMNIGENT_BASE_PATH__ = "/ui";
    window.__OMNIGENT_API_BASE_PATH__ = "/api";
    const content = "/v1/projects/project/files/file/content";
    const keyed = `${content}?${SLICE_KEY_PARAM}=project`;
    const otherKey = `${content}?name=a%20b&${SLICE_KEY_PARAM}=other#section`;
    renderMarkdown(
      [
        `![Screenshot](/api${content})`,
        `![Unprefixed](${content})`,
        `![UI-prefixed](/ui${content})`,
        `[Download](${content}) [Old link](${keyed}) [Other key](${otherKey})`,
      ].join(" "),
    );
    expect(await screen.findByRole("img", { name: "Screenshot" })).toHaveAttribute(
      "src",
      `/api${keyed}`,
    );
    expect(screen.getByRole("img", { name: "Unprefixed" })).toHaveAttribute("src", `/ui${keyed}`);
    expect(screen.getByRole("img", { name: "UI-prefixed" })).toHaveAttribute("src", `/ui${keyed}`);
    expect(screen.getByRole("link", { name: "Download" })).toHaveAttribute("href", `/ui${content}`);
    expect(screen.getByRole("link", { name: "Old link" })).toHaveAttribute("href", `/ui${content}`);
    expect(screen.getByRole("link", { name: "Other key" })).toHaveAttribute(
      "href",
      `/ui${content}?name=a%20b#section`,
    );
  });

  it.each([false, true])(
    "loads an authenticated blob in streaming=%s replies",
    async (streaming) => {
      const result = renderMarkdown("![Screenshot](/workspace/project/shot.png)", { streaming });

      const zoom = await screen.findByRole("button", { name: "Zoom image: Screenshot" });
      expect(screen.getByRole("img", { name: "Screenshot" })).toHaveAttribute(
        "src",
        "blob:workspace-image-1",
      );
      expect(fetchMock).toHaveBeenCalledWith(
        "/v1/sessions/session-main/resources/environments/default/filesystem/shot.png?scope=workspace",
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      );
      expect(createObjectURL.mock.calls[0][0]).toMatchObject({ size: 8, type: "image/png" });
      fireEvent.click(zoom);
      expect(await screen.findByRole("dialog")).toBeVisible();
      result.unmount();
      expect(revokeObjectURL).toHaveBeenCalledWith("blob:workspace-image-1");
    },
  );

  it("saves the loaded image from its download button without reading it again", async () => {
    let respond: (response: Response) => void = () => {};
    fetchMock.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          respond = resolve;
        }),
    );
    const clicked = captureDownloads();
    renderMarkdown("![Screenshot](/workspace/project/shots/shot.png)");

    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    expect(screen.queryByRole("button", { name: "Download image: shot.png" })).toBeNull();
    respond(imageResponse());
    fireEvent.click(await screen.findByRole("button", { name: "Download image: shot.png" }));

    expect(createObjectURL.mock.calls[1][0]).toBe(createObjectURL.mock.calls[0][0]);
    expect(clicked).toEqual([["blob:workspace-image-2", "shot.png"]]);
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("still saves the image from an open preview after its message scrolls away", async () => {
    const clicked = captureDownloads();
    const result = renderMarkdown("![Screenshot](/workspace/project/shot.png)");
    fireEvent.click(await screen.findByRole("button", { name: "Zoom image: Screenshot" }));

    // A virtualized transcript unmounts the row, which revokes its object URL.
    result.update("No image here");
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:workspace-image-1");
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "Download image: shot.png" }),
    );

    expect(createObjectURL.mock.calls[1][0]).toMatchObject({ size: 8, type: "image/png" });
    expect(clicked).toEqual([["blob:workspace-image-2", "shot.png"]]);
  });

  it("loads a typed WebP blob when MIME metadata is absent", async () => {
    const content =
      "UklGRj4AAABXRUJQVlA4IDIAAADQAQCdASoBAAEAAUAmJaACdLoB+AADsAD+6SIf+8+fufP3" +
      "Pn/Rn/+U/fI4/kcf/KBAAA==";
    fetchMock.mockResolvedValue(
      imageResponse({ path: "shot.webp", content_type: null, content, bytes: 70 }),
    );
    renderMarkdown("![Screenshot](shot.webp)");

    await screen.findByRole("button", { name: "Zoom image: Screenshot" });
    expect(screen.getByRole("img", { name: "Screenshot" })).toHaveAttribute(
      "src",
      "blob:workspace-image-1",
    );
    expect(createObjectURL.mock.calls[0][0]).toMatchObject({ size: 70, type: "image/webp" });
  });

  it.each([
    ["shot.png", "shot.png"],
    ["./shot.png", "shot.png"],
    ["shot.JPEG", "shot.JPEG"],
    ["images/my%20shot.png", "images/my%20shot.png"],
    ["images/my%2520shot.png", "images/my%2520shot.png"],
  ])("resolves %s without decoding twice", async (path, encoded) => {
    renderMarkdown(`![Screenshot](${path})`);
    await screen.findByRole("button", { name: "Zoom image: Screenshot" });
    expect(fetchMock.mock.calls[0][0]).toContain(`/filesystem/${encoded}?scope=workspace`);
  });

  it.each([".env", "build.log", "picture", "diagram.svg", "favicon.ico"])(
    "does not read unsupported image path %s",
    async (path) => {
      renderMarkdown(`![Screenshot](${path})`);
      expect(await screen.findByText(path)).toBeVisible();
      expect(fetchMock).not.toHaveBeenCalled();
      expect(document.querySelector("img")).toBeNull();
    },
  );

  it.each([
    "https://example.com/shot.png",
    "//example.com/shot.png",
    "data:image/png;base64,iVBORw0KGgo=",
    "blob:untrusted",
    "file:///workspace/project/shot.png",
    "%2F%2Fexample.com/shot.png",
    "https%3A%2F%2Fexample.com/shot.png",
    "/workspace/project/../shot.png",
    "../shot.png",
    "images/%2e%2e/shot.png",
  ])("does not fetch or expose an image source for %s", async (path) => {
    renderMarkdown(`![Screenshot](${path})`);
    await waitFor(() => expect(document.body.textContent).toMatch(/shot\.png|Image blocked/));
    expect(fetchMock).not.toHaveBeenCalled();
    expect(document.querySelector("img")).toBeNull();
  });

  it("opens an outside-workspace image whose family read failed only when clicked", async () => {
    VIEWER.openFile.mockClear();
    const answerRead = deferFileRead();
    renderMarkdown("![Screenshot](/workspace/project-worktrees/worker/shot.png)");

    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    expect(fetchMock.mock.calls[0][0]).toContain("scope=family");
    await answerRead(new Response("missing", { status: 404 }));
    const chip = screen.getByRole("button", { name: "Open Screenshot (shot.png)" });
    expect(VIEWER.openFile).not.toHaveBeenCalled();
    fireEvent.click(chip);

    expect(VIEWER.openFile).toHaveBeenCalledOnce();
    expect(VIEWER.openFile).toHaveBeenCalledWith("/workspace/project-worktrees/worker/shot.png");
    expect(document.querySelector("img")).toBeNull();
  });

  it("loads an image from a family session's workspace outside this one", async () => {
    fetchMock.mockResolvedValue(imageResponse({}, "family"));
    renderMarkdown("![Screenshot](/workspace/project-worktrees/worker/shot.png)");

    await screen.findByRole("button", { name: "Zoom image: Screenshot" });
    expect(screen.getByRole("img", { name: "Screenshot" })).toHaveAttribute(
      "src",
      "blob:workspace-image-1",
    );
    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/sessions/session-main/resources/environments/default/filesystem/workspace/project-worktrees/worker/shot.png?scope=family&base=host",
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
  });

  it.each([
    ["an old server", false],
    ["a workspace-only acknowledgement", true],
  ] as const)("keeps the chip when %s answers a family read", async (_name, acknowledged) => {
    const answerRead = deferFileRead();
    renderMarkdown("![Screenshot](/workspace/project-worktrees/worker/shot.png)");

    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    await answerRead(imageResponse({}, acknowledged));
    expect(screen.getByRole("button", { name: "Open Screenshot (shot.png)" })).toBeVisible();
    expect(createObjectURL).not.toHaveBeenCalled();
    expect(document.querySelector("img")).toBeNull();
  });

  it("opens a workspace image whose preview failed in the file viewer", async () => {
    VIEWER.openFile.mockClear();
    const answerRead = deferFileRead();
    renderMarkdown("![Screenshot](/workspace/project/shots/shot.png)");

    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    await answerRead(new Response("missing", { status: 404 }));
    fireEvent.click(screen.getByRole("button", { name: "Open Screenshot (shot.png)" }));

    expect(VIEWER.openFile).toHaveBeenCalledOnce();
    expect(VIEWER.openFile).toHaveBeenCalledWith("shots/shot.png");
  });

  describe("a relative image missing at the workspace root", () => {
    const NESTED_VIEWER = { ...VIEWER, sessionHostId: "host-1" };
    const FILES = "/v1/sessions/session-main/resources/environments/default/filesystem";
    const FEATURE_SHOT = ".worktrees/feature/.artifacts/shot.png";
    const OTHER_SHOT = ".claude/worktrees/other/.artifacts/shot.png";
    const FEATURE_CONTROL = ".worktrees/feature/.artifacts/control.png";
    // The control image takes the same reads, so once it shows, the screenshot's have settled.
    const WITH_CONTROL = "![Screenshot](.artifacts/shot.png)\n\n![Control](.artifacts/control.png)";
    const worktree = (path: string, branch: string) => ({
      path,
      branch,
      is_main: path === "/workspace/project",
      detached: false,
    });
    const WORKTREES = [
      worktree("/workspace/project", "main"),
      worktree("/workspace/project/.worktrees/feature", "feature"),
      worktree("/workspace/project/.claude/worktrees/other", "other"),
      worktree("/workspace/project-worktrees/sibling", "sibling"),
    ];

    /** Serve `worktrees`, and each file read at its status in `reads` (404 when unlisted). */
    function serveReads(
      reads: Record<string, 200 | 503>,
      worktrees = WORKTREES,
      family: Response = new Response("missing", { status: 404 }),
    ) {
      fetchMock.mockImplementation((url: string) => {
        if (url.startsWith("/v1/hosts/host-1/worktrees?")) {
          return Promise.resolve(new Response(JSON.stringify({ object: "list", data: worktrees })));
        }
        if (url.endsWith("?scope=family")) return Promise.resolve(family);
        const status = reads[url.slice(FILES.length + 1).split("?")[0]] ?? 404;
        return Promise.resolve(
          status === 200 ? imageResponse() : new Response("unavailable", { status }),
        );
      });
    }

    const fileReads = () =>
      fetchMock.mock.calls.map(([url]) => url as string).filter((url) => url.startsWith(FILES));

    it("loads it from the one nested worktree that has it", async () => {
      serveReads({ [FEATURE_SHOT]: 200 });
      renderMarkdown("![Screenshot](.artifacts/shot.png)", { viewer: NESTED_VIEWER });

      expect(await screen.findByRole("img", { name: "Screenshot" })).toHaveAttribute(
        "src",
        "blob:workspace-image-1",
      );
      // Worktrees outside the workspace root are never read.
      expect(fileReads()).toEqual([
        `${FILES}/.artifacts/shot.png?scope=workspace`,
        `${FILES}/${FEATURE_SHOT}?scope=workspace`,
        `${FILES}/${OTHER_SHOT}?scope=workspace`,
      ]);
    });

    it("loads it from the session family when no nested worktree has it", async () => {
      serveReads({}, WORKTREES, imageResponse({}, "family"));
      renderMarkdown("![Screenshot](.artifacts/shot.png)", { viewer: NESTED_VIEWER });

      expect(await screen.findByRole("img", { name: "Screenshot" })).toHaveAttribute(
        "src",
        "blob:workspace-image-1",
      );
      expect(fileReads()).toEqual([
        `${FILES}/.artifacts/shot.png?scope=workspace`,
        `${FILES}/${FEATURE_SHOT}?scope=workspace`,
        `${FILES}/${OTHER_SHOT}?scope=workspace`,
        `${FILES}/.artifacts/shot.png?scope=family`,
      ]);
    });

    it("asks the session family when no host lists the worktrees", async () => {
      serveReads({}, WORKTREES, imageResponse({}, "family"));
      renderMarkdown("![Screenshot](.artifacts/shot.png)");

      await screen.findByRole("img", { name: "Screenshot" });
      expect(fileReads()).toEqual([
        `${FILES}/.artifacts/shot.png?scope=workspace`,
        `${FILES}/.artifacts/shot.png?scope=family`,
      ]);
    });

    it.each([
      ["no family workspace has it", new Response("missing", { status: 404 })],
      ["an older server rejects a relative family path", new Response("bad", { status: 400 })],
      ["the server acknowledges only a workspace read", imageResponse()],
    ])("keeps the chip when %s", async (_name, family) => {
      serveReads({}, WORKTREES, family);
      renderMarkdown("![Screenshot](.artifacts/shot.png)", { viewer: NESTED_VIEWER });

      const familyRead = `${FILES}/.artifacts/shot.png?scope=family`;
      await waitFor(() => expect(fileReads()).toContain(familyRead));
      await act(async () => {});
      expect(screen.getByRole("button", { name: "Open Screenshot (shot.png)" })).toBeVisible();
      expect(fileReads().filter((url) => url === familyRead)).toHaveLength(1);
      expect(createObjectURL).not.toHaveBeenCalled();
    });

    it.each([
      ["nested worktrees", NESTED_VIEWER, [`${FILES}/${FEATURE_SHOT}`, `${FILES}/${OTHER_SHOT}`]],
      ["no host", VIEWER, []],
    ])(
      "keeps the chip without a family read after %s miss while family reads are off",
      async (_name, viewer, worktreeReads) => {
        serveReads({}, WORKTREES, imageResponse({}, "family"));
        renderMarkdown("![Screenshot](.artifacts/shot.png)", { viewer, familyReads: false });

        const expected = [`${FILES}/.artifacts/shot.png`, ...worktreeReads].map(
          (url) => `${url}?scope=workspace`,
        );
        await waitFor(() => expect(fileReads()).toEqual(expected));
        await act(async () => {});
        expect(fileReads()).toEqual(expected);
        expect(screen.getByRole("button", { name: "Open Screenshot (shot.png)" })).toBeVisible();
        expect(createObjectURL).not.toHaveBeenCalled();
      },
    );

    it("keeps a loaded image when the worktree list changes", async () => {
      serveReads({ [FEATURE_SHOT]: 200 });
      const { client } = renderMarkdown(
        "![Screenshot](.artifacts/shot.png)\n\n![Late](.artifacts/late.png)",
        { viewer: NESTED_VIEWER },
      );
      await screen.findByRole("img", { name: "Screenshot" });

      // A new worktree holds a second screenshot and the only copy of the late image.
      const added = ".worktrees/added/.artifacts";
      serveReads({ [FEATURE_SHOT]: 200, [`${added}/shot.png`]: 200, [`${added}/late.png`]: 200 }, [
        ...WORKTREES,
        worktree("/workspace/project/.worktrees/added", "added"),
      ]);
      await act(() => client.invalidateQueries({ queryKey: ["session-git-worktrees"] }));
      await screen.findByRole("img", { name: "Late" });

      expect(screen.getByRole("img", { name: "Screenshot" })).toHaveAttribute(
        "src",
        "blob:workspace-image-1",
      );
      expect(fileReads().filter((url) => url.includes("/shot.png?"))).toHaveLength(3);
    });

    it.each([
      ["two nested worktrees have it", { [FEATURE_SHOT]: 200, [OTHER_SHOT]: 200 } as const],
      [
        "another nested worktree can't be read",
        { [FEATURE_SHOT]: 200, [OTHER_SHOT]: 503 } as const,
      ],
    ])("keeps the chip when %s", async (_name, reads) => {
      serveReads({ ...reads, [FEATURE_CONTROL]: 200 });
      renderMarkdown(WITH_CONTROL, { viewer: NESTED_VIEWER });

      await screen.findByRole("img", { name: "Control" });
      expect(screen.getByText("shot.png")).toBeVisible();
      expect(screen.queryByRole("img", { name: "Screenshot" })).toBeNull();
      expect(createObjectURL).toHaveBeenCalledOnce();
    });

    it("never searches the worktrees when the root read fails for another reason", async () => {
      serveReads({ ".artifacts/shot.png": 503, [FEATURE_SHOT]: 200, [FEATURE_CONTROL]: 200 });
      renderMarkdown(WITH_CONTROL, { viewer: NESTED_VIEWER });

      await screen.findByRole("img", { name: "Control" });
      expect(screen.getByText("shot.png")).toBeVisible();
      expect(fileReads()).not.toContain(`${FILES}/${FEATURE_SHOT}?scope=workspace`);
    });
  });

  it("names the open button by its filename when the image has no alt text", async () => {
    renderMarkdown("![](/workspace/project-worktrees/worker/shot.png)");
    expect(await screen.findByRole("button", { name: "Open shot.png" })).toHaveTextContent(
      "shot.png",
    );
  });

  it.each(["/workspace/project-worktrees/worker/.env", "diagram.svg"])(
    "keeps a non-raster image path %s inert",
    async (path) => {
      renderMarkdown(`![Screenshot](${path})`);
      expect(await screen.findByRole("img", { name: "Screenshot" })).toBeVisible();
      expect(screen.queryByRole("button", { name: /^Open / })).toBeNull();
    },
  );

  it.each(["../shot.png", "/workspace/project/../shot.png"])(
    "keeps an unresolvable image path %s inert",
    async (path) => {
      renderMarkdown(`![Screenshot](${path})`);
      expect(await screen.findByRole("img", { name: "Screenshot" })).toHaveTextContent("shot.png");
      expect(screen.queryByRole("button", { name: /^Open / })).toBeNull();
    },
  );

  it("keeps a side chat's unpreviewable image inert in its parent's viewer", async () => {
    workspaceEnvironment.mockReturnValue({ data: { root: "/workspace/side", home: "/home/user" } });
    fetchMock.mockResolvedValue(new Response("missing", { status: 404 }));
    renderMarkdown("![Screenshot](/workspace/side/shot.png)", { scopedId: "session-side" });

    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    expect(await screen.findByRole("img", { name: "Screenshot" })).toHaveTextContent("shot.png");
    expect(screen.queryByRole("button", { name: /^Open / })).toBeNull();
  });

  it("keeps images disabled for other markdown surfaces", async () => {
    renderMarkdown("![Screenshot](shot.png)", { enabled: false });
    expect(await screen.findByText("[Image blocked: Screenshot]")).toBeVisible();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("drops srcset and forged workspace-image markers before rendering", async () => {
    renderMarkdown(
      '<img src="shot.png" alt="Screenshot" srcset="https://example.com/remote.png 1x">' +
        '<omnigent-workspace-image data-omnigent-image="outside.png"></omnigent-workspace-image>' +
        '<img src="https://example.com/remote.png" data-omnigent-image="forged.png" alt="Remote">',
    );
    await screen.findByRole("button", { name: "Zoom image: Screenshot" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(document.querySelector("[srcset]")).toBeNull();
    expect(document.querySelectorAll("img")).toHaveLength(1);
  });

  it.each([
    ["missing", () => new Response("missing", { status: 404 })],
    ["denied", () => new Response("denied", { status: 403 })],
    ["offline", () => new Response("offline", { status: 503 })],
    ["old server", () => imageResponse({}, false)],
    ["SVG", () => imageResponse({ content_type: "image/svg+xml" })],
    ["HTML", () => imageResponse({ content_type: "text/html" })],
    ["empty MIME type", () => imageResponse({ content_type: "" })],
    ["unknown MIME type", () => imageResponse({ content_type: "application/octet-stream" })],
    ["truncated", () => imageResponse({ truncated: true })],
    ["oversized", () => imageResponse({ bytes: MAX_IMAGE_BYTES + 1 })],
    [
      "oversized encoding with a small declared size",
      () => imageResponse({ content: "A".repeat(MAX_ENCODED_LENGTH + 4) }),
    ],
    [
      "oversized decoded bytes with a small declared size",
      () => imageResponse({ content: "A".repeat(MAX_ENCODED_LENGTH) }),
    ],
    ["invalid base64", () => imageResponse({ content: "invalid!" })],
    ["rejected request", () => new Error("connection closed")],
  ])("keeps a filename chip for %s", async (_name, response) => {
    let finishRequest!: (response: Response) => void;
    let rejectRequest!: (error: Error) => void;
    const request = new Promise<Response>((resolve, reject) => {
      finishRequest = resolve;
      rejectRequest = reject;
    });
    fetchMock.mockReturnValue(request);
    renderMarkdown("![Screenshot](shot.png)");
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    await act(async () => {
      const result = response();
      if (result instanceof Error) rejectRequest(result);
      else finishRequest(result);
      await request.catch(() => {});
    });
    expect(screen.getByText("shot.png")).toBeVisible();
    expect(createObjectURL).not.toHaveBeenCalled();
    expect(document.querySelector("img")).toBeNull();
  });

  it("accepts exactly 10 MiB of decoded image bytes", async () => {
    fetchMock.mockResolvedValue(
      imageResponse({ content: btoa("\0".repeat(MAX_IMAGE_BYTES)), bytes: MAX_IMAGE_BYTES }),
    );
    renderMarkdown("![Screenshot](shot.png)");
    await screen.findByRole("button", { name: "Zoom image: Screenshot" });
    expect(createObjectURL.mock.calls[0][0]).toMatchObject({
      size: MAX_IMAGE_BYTES,
      type: "image/png",
    });
  });

  it("falls back when image decoding fails", async () => {
    renderMarkdown("![Screenshot](shot.png)");
    const zoom = await screen.findByRole("button", { name: "Zoom image: Screenshot" });
    fireEvent.error(zoom.querySelector("img")!);
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:workspace-image-1");
    expect(screen.getByText("shot.png")).toBeVisible();
    expect(document.querySelector("img")).toBeNull();
  });

  it("uses the side chat's session and workspace instead of its parent's", async () => {
    workspaceEnvironment.mockReturnValue({ data: { root: "/workspace/side", home: "/home/user" } });
    renderMarkdown("![Screenshot](/workspace/side/shot.png)", { scopedId: "session-side" });
    await screen.findByRole("button", { name: "Zoom image: Screenshot" });
    expect(workspaceEnvironment).toHaveBeenCalledWith("session-side");
    expect(fetchMock.mock.calls[0][0]).toContain("/sessions/session-side/");
  });

  it("uses the grid pane's own workspace without fetching another environment", async () => {
    renderMarkdown("![Screenshot](/workspace/grid/shot.png)", {
      scopedId: "session-grid",
      viewer: { ...VIEWER, conversationId: "session-grid", workspaceRoot: "/workspace/grid" },
    });
    await screen.findByRole("button", { name: "Zoom image: Screenshot" });
    expect(workspaceEnvironment).toHaveBeenCalledWith(undefined);
    expect(fetchMock.mock.calls[0][0]).toContain("/sessions/session-grid/");
  });

  it("waits for the workspace root and never fetches without a session", async () => {
    // Only chat file links fall back to the bound workspace until the environment answers.
    const coldViewer = {
      ...VIEWER,
      workspaceRoot: null,
      pendingWorkspaceRoot: "/workspace/project",
    };
    const result = renderMarkdown("![Screenshot](/workspace/project/shot.png)", {
      viewer: coldViewer,
    });
    expect(await screen.findByText("shot.png")).toBeVisible();
    expect(fetchMock).not.toHaveBeenCalled();
    result.update("![Screenshot](/workspace/project/shot.png)");
    await screen.findByRole("button", { name: "Zoom image: Screenshot" });
    result.update("![Screenshot](other.png)", { ...VIEWER, conversationId: undefined });
    expect(await screen.findByText("other.png")).toBeVisible();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(document.querySelector("img")).toBeNull();
  });

  it("aborts replaced reads, ignores late results and revokes old blobs", async () => {
    let finishFirst!: (response: Response) => void;
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishFirst = resolve;
        }),
    );
    const result = renderMarkdown("![Screenshot](first.png)");
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const firstSignal = fetchMock.mock.calls[0][1].signal as AbortSignal;
    result.update("![Screenshot](second.png)");
    await screen.findByRole("button", { name: "Zoom image: Screenshot" });
    expect(firstSignal.aborted).toBe(true);
    await act(async () => finishFirst(imageResponse()));
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("img", { name: "Screenshot" })).toHaveAttribute(
      "src",
      "blob:workspace-image-1",
    );
    expect(revokeObjectURL).not.toHaveBeenCalled();
    result.update("![Screenshot](third.png)", { ...VIEWER, conversationId: "session-other" });
    await waitFor(() => expect(createObjectURL).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("img", { name: "Screenshot" })).toHaveAttribute(
      "src",
      "blob:workspace-image-2",
    );
    expect(revokeObjectURL.mock.calls).toEqual([["blob:workspace-image-1"]]);
    expect(fetchMock.mock.calls[2][0]).toContain("/sessions/session-other/");
    result.unmount();
    expect(revokeObjectURL.mock.calls).toEqual([
      ["blob:workspace-image-1"],
      ["blob:workspace-image-2"],
    ]);
  });
});
