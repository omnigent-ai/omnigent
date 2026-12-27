import { beforeEach, describe, expect, it, vi } from "vitest";
import type * as SessionsApi from "@/lib/sessionsApi";

const bridge = vi.hoisted(() => ({
  openInMainWindow: vi.fn(),
  dismiss: vi.fn(),
  filePicker: vi.fn(),
  announceSupport: vi.fn(),
  withdrawLaunchNote: vi.fn(),
  settleLaunchNote: vi.fn(),
}));
const bridgeOf = vi.hoisted(() => vi.fn());
vi.mock("@/lib/nativeBridge", () => ({ floatingComposerBridge: bridgeOf }));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApi>()),
  postEvent: vi.fn(),
  fetchSessionItemsPage: vi.fn(),
}));
vi.mock("@/lib/userInputDelivery", () => ({ sendVerdictFromServer: vi.fn() }));
vi.mock("@/store/chatStore", () => ({ uploadFileBlocks: vi.fn() }));

import { ApiError, fetchSessionItemsPage, postEvent } from "@/lib/sessionsApi";
import { sendVerdictFromServer } from "@/lib/userInputDelivery";
import { uploadFileBlocks } from "@/store/chatStore";
import type { FloatingLaunchRequest } from "@/shell/composerPresentation";
import {
  launchFromPanel,
  LAUNCH_MESSAGE_MAX_BYTES,
  OPEN_FAILED_ERROR,
  SEND_FAILED_ERROR,
  SEND_UNKNOWN_ERROR,
} from "./floatingLaunch";

const request = (overrides: Partial<FloatingLaunchRequest> = {}): FloatingLaunchRequest => ({
  sessionId: "conv_1",
  text: "Fix the build",
  skill: null,
  inputAccepted: false,
  ...overrides,
});

/** The stable id the launch posted its message under. */
const postedStableId = () =>
  (vi.mocked(postEvent).mock.calls[0]![1].data as { stable_id: string }).stable_id;

const delivered = { error: null, freshComposer: true };
const failed = { error: SEND_FAILED_ERROR, freshComposer: false };
const unknown = { error: SEND_UNKNOWN_ERROR, freshComposer: false };

beforeEach(() => {
  vi.clearAllMocks();
  bridgeOf.mockReturnValue(bridge);
  bridge.openInMainWindow.mockResolvedValue({ ok: true });
  vi.mocked(uploadFileBlocks).mockResolvedValue([]);
  vi.mocked(postEvent).mockResolvedValue({ queued: false } as Awaited<
    ReturnType<typeof postEvent>
  >);
});

describe("launchFromPanel", () => {
  it("opens the session in a main window, then posts the message once with its files", async () => {
    const file = new File(["x"], "notes.txt", { type: "text/plain" });
    vi.mocked(uploadFileBlocks).mockResolvedValue([
      { type: "input_file", file_id: "file_1", filename: "notes.txt" },
    ]);

    const outcome = await launchFromPanel(request({ files: [file] }));

    expect(bridge.openInMainWindow).toHaveBeenCalledWith(
      "/c/conv_1",
      null,
      expect.objectContaining({ sessionId: "conv_1" }),
    );
    expect(uploadFileBlocks).toHaveBeenCalledWith("conv_1", [file]);
    expect(postEvent).toHaveBeenCalledTimes(1);
    // No hold for an offline host: the panel can't resend later.
    expect(postEvent).toHaveBeenCalledWith("conv_1", {
      type: "message",
      data: {
        role: "user",
        content: [
          { type: "input_file", file_id: "file_1", filename: "notes.txt" },
          { type: "input_text", text: "Fix the build" },
        ],
        stable_id: postedStableId(),
      },
    });
    expect(outcome).toEqual(delivered);
  });

  it("posts nothing when the create already carried the message", async () => {
    const outcome = await launchFromPanel(request({ inputAccepted: true }));

    expect(bridge.openInMainWindow).toHaveBeenCalledWith("/c/conv_1", null, null);
    expect(postEvent).not.toHaveBeenCalled();
    expect(outcome).toEqual(delivered);
  });

  it("sends a bundled skill as a slash command", async () => {
    await launchFromPanel(request({ text: "/review 12", skill: { name: "review", args: "12" } }));

    expect(uploadFileBlocks).not.toHaveBeenCalled();
    expect(postEvent).toHaveBeenCalledWith("conv_1", {
      type: "slash_command",
      data: { kind: "skill", name: "review", arguments: "12", stable_id: postedStableId() },
    });
  });

  it("gives a skill launch no note and reads no attachment, and posts it once", async () => {
    const file = new File(["x"], "a.txt");
    const arrayBuffer = vi.spyOn(file, "arrayBuffer");

    await launchFromPanel(
      request({ text: "/review 12", skill: { name: "review", args: "12" }, files: [file] }),
    );

    expect(bridge.openInMainWindow).toHaveBeenCalledWith("/c/conv_1", null, null);
    expect(arrayBuffer).not.toHaveBeenCalled();
    expect(uploadFileBlocks).not.toHaveBeenCalled();
    expect(postEvent).toHaveBeenCalledTimes(1);
  });

  it("withdraws nothing for a failed launch that had no note", async () => {
    vi.mocked(postEvent).mockResolvedValue({ queued: false, denied: true } as Awaited<
      ReturnType<typeof postEvent>
    >);

    await launchFromPanel(request({ text: "/review 12", skill: { name: "review", args: "12" } }));

    expect(bridge.withdrawLaunchNote).not.toHaveBeenCalled();
  });

  it("keeps the prompt when the server answers with a refusal", async () => {
    vi.mocked(postEvent).mockRejectedValue(
      new ApiError("The runner didn't come online", 503, "runner_unavailable"),
    );

    expect(await launchFromPanel(request())).toEqual(failed);
    expect(sendVerdictFromServer).not.toHaveBeenCalled();
  });

  it("keeps the prompt when a policy denies the message", async () => {
    vi.mocked(postEvent).mockResolvedValue({ queued: false, denied: true } as Awaited<
      ReturnType<typeof postEvent>
    >);

    expect(await launchFromPanel(request())).toEqual(failed);
  });

  it("keeps the prompt without posting when an attachment can't upload", async () => {
    vi.mocked(uploadFileBlocks).mockRejectedValue(new TypeError("Failed to fetch"));

    expect(await launchFromPanel(request({ files: [new File(["x"], "a.txt")] }))).toEqual(failed);
    expect(postEvent).not.toHaveBeenCalled();
  });

  describe("with no answer to the post, asks the server", () => {
    beforeEach(() => {
      vi.mocked(postEvent).mockRejectedValue(new TypeError("Failed to fetch"));
      vi.mocked(sendVerdictFromServer).mockResolvedValue("delivered");
    });

    const withItems = (ids: (stableId: string) => string[], hasMore = false) =>
      vi.mocked(fetchSessionItemsPage).mockImplementation(async () => ({
        items: ids(postedStableId()).map((id) => ({ id }) as never),
        hasMore,
      }));

    it("and starts fresh once the stored message wasn't refused", async () => {
      withItems((stableId) => [stableId]);

      expect(await launchFromPanel(request())).toEqual(delivered);
      expect(sendVerdictFromServer).toHaveBeenCalledWith("conv_1", postedStableId());
    });

    it("and keeps the prompt when the runner refused it", async () => {
      vi.mocked(sendVerdictFromServer).mockResolvedValue("refused");

      expect(await launchFromPanel(request())).toEqual(failed);
    });

    // A native runner takes the message before its transcript stores it.
    it("and can't tell when history doesn't have the message yet", async () => {
      withItems(() => ["other"]);

      expect(await launchFromPanel(request())).toEqual(unknown);
    });

    it("and can't tell from a history page with more before it", async () => {
      withItems(() => ["other"], true);

      expect(await launchFromPanel(request())).toEqual(unknown);
    });

    it("and can't tell when the server can't be read either", async () => {
      vi.mocked(sendVerdictFromServer).mockResolvedValue(null);

      expect(await launchFromPanel(request())).toEqual(unknown);
      expect(fetchSessionItemsPage).not.toHaveBeenCalled();
    });

    it("and can't tell when history can't be read", async () => {
      vi.mocked(fetchSessionItemsPage).mockRejectedValue(new TypeError("Failed to fetch"));

      expect(await launchFromPanel(request())).toEqual(unknown);
    });
  });

  it("never rejects: a delivery step that throws comes back as unknown", async () => {
    vi.mocked(postEvent).mockRejectedValue(new TypeError("Failed to fetch"));
    vi.mocked(sendVerdictFromServer).mockRejectedValue(new Error("unexpected"));

    await expect(launchFromPanel(request())).resolves.toEqual(unknown);
  });

  it("logs a rejected open, and still posts the message", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const gone = new Error("gone");
    bridge.openInMainWindow.mockRejectedValue(gone);

    expect(await launchFromPanel(request())).toEqual({
      error: OPEN_FAILED_ERROR,
      freshComposer: true,
    });
    expect(warn).toHaveBeenCalledWith(
      "[floatingComposer] couldn't open a launch in a main window:",
      gone,
    );
    expect(postEvent).toHaveBeenCalledTimes(1);
    warn.mockRestore();
  });

  it("still sends the message when the shell throws while opening the session", async () => {
    bridge.openInMainWindow.mockImplementation(() => {
      throw new Error("gone");
    });

    expect(await launchFromPanel(request())).toEqual({
      error: OPEN_FAILED_ERROR,
      freshComposer: true,
    });
    expect(postEvent).toHaveBeenCalledTimes(1);
  });

  it("keeps the prompt when neither the open nor the send worked", async () => {
    bridge.openInMainWindow.mockRejectedValue(new Error("gone"));
    vi.mocked(postEvent).mockResolvedValue({ queued: false, denied: true } as Awaited<
      ReturnType<typeof postEvent>
    >);

    // The failure text points to the sidebar, so it holds whether or not a window opened.
    expect(await launchFromPanel(request())).toEqual(failed);
    expect(SEND_FAILED_ERROR).toMatch(/sidebar/);
  });

  it.each([
    [
      "couldn't be shown",
      () => bridge.openInMainWindow.mockResolvedValue({ ok: false, error: "window-loading" }),
    ],
    ["failed to open", () => bridge.openInMainWindow.mockRejectedValue(new Error("gone"))],
    ["has no shell to open it", () => bridgeOf.mockReturnValue(undefined)],
  ])("still sends the message when the session %s", async (_case, arrange) => {
    arrange();

    const outcome = await launchFromPanel(request());

    expect(postEvent).toHaveBeenCalledTimes(1);
    expect(outcome).toEqual({ error: OPEN_FAILED_ERROR, freshComposer: true });
  });

  describe("with a launch note for the main window", () => {
    /** The note the panel handed the main window, which is the third argument of the open. */
    const shownNote = () =>
      vi.mocked(bridge.openInMainWindow).mock.calls[0]![2] as { stableId: string };

    it("shows the message as a note before posting it, under the same id the post carries", async () => {
      const file = new File(["hello"], "notes.txt", { type: "text/plain" });
      vi.mocked(uploadFileBlocks).mockResolvedValue([
        { type: "input_file", file_id: "file_1", filename: "notes.txt" },
      ]);

      const outcome = await launchFromPanel(request({ files: [file] }));

      expect(bridge.openInMainWindow).toHaveBeenCalledTimes(1);
      const [path, message, note] = vi.mocked(bridge.openInMainWindow).mock.calls[0]!;
      expect(path).toBe("/c/conv_1");
      expect(message).toBeNull();
      expect(note).toMatchObject({
        sessionId: "conv_1",
        text: "Fix the build",
        files: [expect.objectContaining({ name: "notes.txt", type: "text/plain" })],
      });
      expect(shownNote().stableId).toMatch(/^[0-9a-f]{32}$/);
      expect(postEvent).toHaveBeenCalledTimes(1);
      expect(postedStableId()).toBe(shownNote().stableId);
      expect(vi.mocked(bridge.openInMainWindow).mock.invocationCallOrder[0]!).toBeLessThan(
        vi.mocked(postEvent).mock.invocationCallOrder[0]!,
      );
      expect(outcome).toEqual(delivered);
      expect(bridge.withdrawLaunchNote).not.toHaveBeenCalled();
      // The post succeeded, so the note is settled rather than withdrawn.
      expect(bridge.settleLaunchNote).toHaveBeenCalledWith("conv_1", shownNote().stableId);
    });

    it("hands the note the attachment's bytes, as they were read", async () => {
      const file = new File([new Uint8Array([104, 105])], "a.txt", { type: "text/plain" });

      await launchFromPanel(request({ files: [file] }));

      const [, , note] = vi.mocked(bridge.openInMainWindow).mock.calls[0]!;
      expect(note.files).toEqual([expect.objectContaining({ name: "a.txt", type: "text/plain" })]);
      expect(Array.from(note.files[0].bytes)).toEqual([104, 105]);
    });

    it("gives no note for an attachment it can't read, and still posts once", async () => {
      const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
      const broken = new File(["x"], "broken.txt");
      vi.spyOn(broken, "arrayBuffer").mockRejectedValue(new Error("unreadable"));

      expect(await launchFromPanel(request({ files: [broken] }))).toEqual(delivered);
      expect(warn).toHaveBeenCalledWith(
        "[floatingComposer] couldn't prepare a launch's note:",
        expect.any(Error),
      );
      expect(bridge.openInMainWindow).toHaveBeenCalledWith("/c/conv_1", null, null);
      expect(postEvent).toHaveBeenCalledTimes(1);
      warn.mockRestore();
    });

    it("builds no note, and reads no attachment, on a shell that can't settle one", async () => {
      bridgeOf.mockReturnValue({
        openInMainWindow: vi.fn().mockResolvedValue({ ok: true }),
        withdrawLaunchNote: vi.fn(),
      });
      const file = new File(["x"], "notes.txt", { type: "text/plain" });
      const arrayBuffer = vi.spyOn(file, "arrayBuffer");

      expect(await launchFromPanel(request({ files: [file] }))).toEqual(delivered);
      expect(arrayBuffer).not.toHaveBeenCalled();
      expect(postEvent).toHaveBeenCalledTimes(1);
    });

    it("withdraws its note when the server refuses the post", async () => {
      vi.mocked(postEvent).mockResolvedValue({
        denied: true,
      } as Awaited<ReturnType<typeof postEvent>>);

      expect(await launchFromPanel(request())).toEqual(failed);
      expect(bridge.withdrawLaunchNote).toHaveBeenCalledWith("conv_1", shownNote().stableId);
    });

    it("withdraws its note when the outcome of the post is unknown", async () => {
      vi.mocked(postEvent).mockRejectedValue(new Error("connection reset"));
      vi.mocked(sendVerdictFromServer).mockResolvedValue(null);

      expect(await launchFromPanel(request())).toEqual(unknown);
      expect(bridge.withdrawLaunchNote).toHaveBeenCalledWith("conv_1", shownNote().stableId);
    });

    it("sends no note over the shared size cap, and still posts once", async () => {
      const big = new File(["x"], "big.bin", { type: "application/octet-stream" });
      const arrayBuffer = vi.spyOn(big, "arrayBuffer");
      Object.defineProperty(big, "size", { value: LAUNCH_MESSAGE_MAX_BYTES + 1 });

      await launchFromPanel(request({ files: [big] }));

      expect(arrayBuffer).not.toHaveBeenCalled();
      expect(bridge.openInMainWindow).toHaveBeenCalledWith("/c/conv_1", null, null);
      expect(postEvent).toHaveBeenCalledTimes(1);
    });

    it("still posts once on a shell that predates notes, with nothing to withdraw", async () => {
      bridgeOf.mockReturnValue({ openInMainWindow: vi.fn().mockResolvedValue({ ok: true }) });
      vi.mocked(postEvent).mockRejectedValue(new Error("connection reset"));
      vi.mocked(sendVerdictFromServer).mockResolvedValue(null);

      expect(await launchFromPanel(request())).toEqual(unknown);
      expect(postEvent).toHaveBeenCalledTimes(1);
    });
  });
});
