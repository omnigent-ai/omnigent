// Unit tests for useComposerAttachments — the shared attachment state behind
// both composer surfaces. Exercised through the hook's public API so the
// assertions pin behavior (which files attach, what the error reads, when
// paste is claimed) rather than internal state wiring.

import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, onTestFinished, vi } from "vitest";
import { createFakeComposerSurface } from "@/components/composer/engine/testing/fakeComposerSurface";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import {
  FALLBACK_SERVER_INFO,
  type FilesystemAttachmentsInfo,
  type ServerInfo,
} from "@/lib/capabilities";
import { useComposerAttachments } from "./useComposerAttachments";

function textFile(name = "notes.txt"): File {
  return new File(["hello"], name, { type: "text/plain" });
}

function pngFile(name = "shot.png"): File {
  return new File([new Uint8Array(10)], name, { type: "image/png" });
}

/** An unsupported file — validation rejects it before any upload exists. */
function videoFile(name = "clip.avi"): File {
  return new File([new Uint8Array(10)], name, { type: "video/x-msvideo" });
}

/** Clipboard items as a real paste carries them: text and/or file entries. */
function pasteEvent({
  text,
  files = [],
  nullFile = false,
}: {
  text?: string;
  files?: File[];
  nullFile?: boolean;
}) {
  const preventDefault = vi.fn();
  const items: { kind: string; type: string; getAsFile: () => File | null }[] = [];
  if (text !== undefined) {
    items.push({ kind: "string", type: "text/plain", getAsFile: () => null });
  }
  for (const file of files) {
    items.push({ kind: "file", type: file.type, getAsFile: () => file });
  }
  if (nullFile) {
    // Some clipboard entries report kind "file" but yield no File object;
    // they must be skipped, not attached.
    items.push({ kind: "file", type: "image/png", getAsFile: () => null });
  }
  const getData = (type: string) => (type === "text/plain" ? (text ?? "") : "");
  const target = document.createElement("textarea");
  const event = { clipboardData: { items, getData }, currentTarget: target, preventDefault };
  return {
    event: event as unknown as React.ClipboardEvent<HTMLTextAreaElement>,
    preventDefault,
    target,
  };
}

/** Render under a server reporting *policy* from `/v1/info`. */
function withPolicy(policy: FilesystemAttachmentsInfo) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, filesystem_attachments: policy }}>
        {children}
      </CapabilitiesProvider>
    );
  };
}

describe("useComposerAttachments", () => {
  it("validates added and pasted files against the server's policy", () => {
    const { result } = renderHook(() => useComposerAttachments(), {
      wrapper: withPolicy({ extensions: [".gz"], all_types: false }),
    });
    const gz = new File([new Uint8Array(4)], "trace.gz", { type: "application/gzip" });
    // A default filesystem type the policy leaves out.
    const zip = new File([new Uint8Array(4)], "bundle.zip", { type: "application/zip" });

    act(() => result.current.addFiles([gz, zip]));
    expect(result.current.files).toEqual([gz]);
    expect(result.current.attachmentError).toContain("bundle.zip");
    expect(result.current.accept?.split(",")).toContain(".gz");

    const pasted = new File([new Uint8Array(4)], "more.gz", { type: "application/gzip" });
    act(() => result.current.onPaste(pasteEvent({ files: [pasted] }).event));
    expect(result.current.files).toEqual([gz, pasted]);
  });

  it("rechecks files added while the server's policy was loading", () => {
    let info: ServerInfo | "loading" = "loading";
    const onRemoved = vi.fn();
    const { result, rerender } = renderHook(() => useComposerAttachments({ onRemoved }), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <CapabilitiesProvider info={info}>{children}</CapabilitiesProvider>
      ),
    });
    const notes = textFile();
    const zip = new File([new Uint8Array(4)], "bundle.zip", { type: "application/zip" });
    // The defaults accept a .zip until the server says otherwise.
    act(() => result.current.addFiles([notes, zip]));
    expect(result.current.files).toEqual([notes, zip]);

    info = {
      ...FALLBACK_SERVER_INFO,
      filesystem_attachments: { extensions: [], all_types: false },
    };
    rerender();

    expect(result.current.files).toEqual([notes]);
    expect(result.current.attachmentError).toContain("bundle.zip");
    // The removed files are reported, so a composer can drop their chips.
    expect(onRemoved).toHaveBeenCalledExactlyOnceWith([zip]);
  });

  it("starts empty by default and seeds from initialFiles", () => {
    const empty = renderHook(() => useComposerAttachments());
    expect(empty.result.current.files).toEqual([]);
    expect(empty.result.current.attachmentError).toBeNull();

    const seeded = renderHook(() =>
      useComposerAttachments({ initialFiles: [textFile(), pngFile()] }),
    );
    expect(seeded.result.current.files.map((f) => f.name)).toEqual(["notes.txt", "shot.png"]);
  });

  it("accepts valid files and appends them to the existing list", () => {
    const { result } = renderHook(() => useComposerAttachments({ initialFiles: [textFile()] }));
    const image = pngFile();

    act(() => result.current.addFiles([image]));

    expect(result.current.files.map((f) => f.name)).toEqual(["notes.txt", "shot.png"]);
    expect(result.current.attachmentError).toBeNull();
  });

  it("keeps the supported files from a mixed batch and names every rejection", () => {
    const { result } = renderHook(() => useComposerAttachments());

    act(() => result.current.addFiles([textFile(), videoFile(), videoFile("clip2.avi")]));

    expect(result.current.files.map((f) => f.name)).toEqual(["notes.txt"]);
    const error = result.current.attachmentError ?? "";
    // Both rejections surface, joined in incoming-file order so the notice
    // reads in the order the user picked the files.
    const lines = error.split("\n");
    expect(lines).toHaveLength(2);
    expect(lines[0]).toContain("clip.avi");
    expect(lines[1]).toContain("clip2.avi");
  });

  it("clears a stale rejection when a clean batch arrives", () => {
    const { result } = renderHook(() => useComposerAttachments());
    act(() => result.current.addFiles([videoFile()]));
    expect(result.current.attachmentError).not.toBeNull();

    act(() => result.current.addFiles([textFile()]));

    expect(result.current.attachmentError).toBeNull();
    expect(result.current.files.map((f) => f.name)).toEqual(["notes.txt"]);
  });

  it("removeFile drops the indexed chip and clears the error", () => {
    const { result } = renderHook(() => useComposerAttachments());
    act(() => result.current.addFiles([textFile(), videoFile(), pngFile()]));
    expect(result.current.attachmentError).not.toBeNull();

    act(() => result.current.removeFile(0));

    expect(result.current.files.map((f) => f.name)).toEqual(["shot.png"]);
    expect(result.current.attachmentError).toBeNull();
  });

  it("fires onAccepted with the accepted files only when something attached", () => {
    const onAccepted = vi.fn();
    const { result } = renderHook(() => useComposerAttachments({ onAccepted }));
    const ok = textFile();

    act(() => result.current.addFiles([ok, videoFile()]));
    expect(onAccepted).toHaveBeenCalledTimes(1);
    expect(onAccepted).toHaveBeenCalledWith([ok]);

    // A fully rejected batch appends nothing, so the side effect stays silent.
    act(() => result.current.addFiles([videoFile("nope.avi")]));
    expect(onAccepted).toHaveBeenCalledTimes(1);
  });

  it("fires onRemoved with the removed file after a removal", () => {
    const onRemoved = vi.fn();
    const notes = textFile();
    const { result } = renderHook(() =>
      useComposerAttachments({ initialFiles: [notes], onRemoved }),
    );

    act(() => result.current.removeFile(0));

    expect(onRemoved).toHaveBeenCalledExactlyOnceWith([notes]);
    expect(result.current.files).toEqual([]);
  });

  it("releases and reclaims files without reporting a removal or repeating a file", () => {
    const onRemoved = vi.fn();
    const [notes, shot] = [textFile(), pngFile()];
    const { result } = renderHook(() =>
      useComposerAttachments({ initialFiles: [notes, shot], onRemoved }),
    );

    act(() => result.current.releaseFiles([notes]));
    expect(result.current.files).toEqual([shot]);

    act(() => result.current.reclaimFiles([notes, shot]));
    expect(result.current.files).toEqual([shot, notes]);
    expect(onRemoved).not.toHaveBeenCalled();
  });

  it("onPaste attaches clipboard files and claims the event without inserting text", () => {
    const { result } = renderHook(() => useComposerAttachments());
    const { event, preventDefault, target } = pasteEvent({
      text: "shot.png",
      files: [pngFile(), textFile()],
    });

    act(() => result.current.onPaste(event));

    expect(preventDefault).toHaveBeenCalledTimes(1);
    expect(result.current.files.map((f) => f.name)).toEqual(["shot.png", "notes.txt"]);
    expect(target.value).toBe("");
  });

  it("onPaste inserts a text-only paste as typed input", () => {
    const { result } = renderHook(() => useComposerAttachments());
    const { event, preventDefault, target } = pasteEvent({ text: "hello world" });

    act(() => result.current.onPaste(event));

    expect(preventDefault).toHaveBeenCalledTimes(1);
    expect(target.value).toBe("hello world");
    expect(result.current.files).toEqual([]);
  });

  it("onPaste ignores non-file kinds and null file payloads", () => {
    const { result } = renderHook(() => useComposerAttachments());
    const { event, target } = pasteEvent({ text: "hi", nullFile: true });

    act(() => result.current.onPaste(event));

    // No usable file → nothing attached; the text is inserted instead.
    expect(result.current.files).toEqual([]);
    expect(target.value).toBe("hi");
  });

  it("replaceFiles swaps the list wholesale and revalidates the replacement", () => {
    const { result } = renderHook(() => useComposerAttachments({ initialFiles: [textFile()] }));

    act(() => result.current.replaceFiles([pngFile(), videoFile()]));

    // The seeded file is gone; the rejected replacement never lands.
    expect(result.current.files.map((f) => f.name)).toEqual(["shot.png"]);
    expect(result.current.attachmentError).toContain("clip.avi");
  });

  it("replaceFiles with a clean batch clears a stale error", () => {
    const { result } = renderHook(() => useComposerAttachments());
    act(() => result.current.addFiles([videoFile()]));
    expect(result.current.attachmentError).not.toBeNull();

    act(() => result.current.replaceFiles([pngFile()]));

    expect(result.current.files.map((f) => f.name)).toEqual(["shot.png"]);
    expect(result.current.attachmentError).toBeNull();
  });

  it("seeds initialFiles verbatim, without validating them", () => {
    // Trusted input is not re-checked on the way in — re-validating could
    // silently drop files the composer already accepted.
    const { result } = renderHook(() => useComposerAttachments({ initialFiles: [videoFile()] }));

    expect(result.current.files.map((f) => f.name)).toEqual(["clip.avi"]);
    expect(result.current.attachmentError).toBeNull();
  });

  it("restoreFiles sets the list without validating it", () => {
    const { result } = renderHook(() => useComposerAttachments());
    act(() => result.current.restoreFiles([videoFile()]));

    expect(result.current.files.map((f) => f.name)).toEqual(["clip.avi"]);
    expect(result.current.attachmentError).toBeNull();
  });

  it("restoreFiles leaves a pre-existing rejection notice untouched", () => {
    const { result } = renderHook(() => useComposerAttachments());
    act(() => result.current.addFiles([textFile(), videoFile()]));
    const notice = result.current.attachmentError;
    expect(notice).toContain("clip.avi");

    act(() => result.current.restoreFiles([textFile()]));

    expect(result.current.files.map((f) => f.name)).toEqual(["notes.txt"]);
    // The exact same notice string — an implementation that cleared or
    // recomputed it on restore would fail here.
    expect(result.current.attachmentError).toBe(notice);
  });

  it("clearError clears the notice without touching the files", () => {
    const { result } = renderHook(() => useComposerAttachments());
    act(() => result.current.addFiles([textFile(), videoFile()]));

    act(() => result.current.clearError());

    expect(result.current.attachmentError).toBeNull();
    expect(result.current.files.map((f) => f.name)).toEqual(["notes.txt"]);
  });

  it("clear empties the files and the notice", () => {
    const { result } = renderHook(() => useComposerAttachments());
    act(() => result.current.addFiles([textFile(), videoFile()]));

    act(() => result.current.clear());

    expect(result.current.files).toEqual([]);
    expect(result.current.attachmentError).toBeNull();
  });

  it("keeps every action's identity stable across rerenders", () => {
    // Effect-facing consumers list these in dependency arrays; a fresh
    // function each render would re-fire their effects in a loop.
    const { result, rerender } = renderHook(
      ({ accepted, removed }: { accepted: () => void; removed: () => void }) =>
        useComposerAttachments({ onAccepted: accepted, onRemoved: removed }),
      { initialProps: { accepted: vi.fn(), removed: vi.fn() } },
    );
    const before = { ...result.current };

    act(() => result.current.addFiles([textFile()]));
    rerender({ accepted: vi.fn(), removed: vi.fn() });

    expect(result.current.addFiles).toBe(before.addFiles);
    expect(result.current.removeFile).toBe(before.removeFile);
    expect(result.current.releaseFiles).toBe(before.releaseFiles);
    expect(result.current.reclaimFiles).toBe(before.reclaimFiles);
    expect(result.current.replaceFiles).toBe(before.replaceFiles);
    expect(result.current.restoreFiles).toBe(before.restoreFiles);
    expect(result.current.onPaste).toBe(before.onPaste);
    expect(result.current.clearError).toBe(before.clearError);
    expect(result.current.clear).toBe(before.clear);
  });

  it("invokes the latest option callbacks through the stable actions", () => {
    const first = vi.fn();
    const second = vi.fn();
    const { result, rerender } = renderHook(
      ({ cb }: { cb: (files: File[]) => void }) => useComposerAttachments({ onAccepted: cb }),
      { initialProps: { cb: first } },
    );
    rerender({ cb: second });

    const file = textFile();
    act(() => result.current.addFiles([file]));

    expect(first).not.toHaveBeenCalled();
    expect(second).toHaveBeenCalledWith([file]);
  });

  it("invokes the latest onRemoved through the stable removeFile action", () => {
    const first = vi.fn();
    const second = vi.fn();
    const { result, rerender } = renderHook(
      ({ cb }: { cb: () => void }) =>
        useComposerAttachments({ initialFiles: [textFile()], onRemoved: cb }),
      { initialProps: { cb: first } },
    );
    rerender({ cb: second });

    act(() => result.current.removeFile(0));

    expect(first).not.toHaveBeenCalled();
    expect(second).toHaveBeenCalledTimes(1);
  });

  it("does not invoke onAccepted when a batch rejects every file", () => {
    const onAccepted = vi.fn();
    const { result } = renderHook(() => useComposerAttachments({ onAccepted }));

    act(() => result.current.addFiles([videoFile(), videoFile("clip2.avi")]));

    expect(result.current.files).toEqual([]);
    expect(result.current.attachmentError).not.toBeNull();
    expect(onAccepted).not.toHaveBeenCalled();
  });

  it("applies initialFiles at mount only, ignoring later prop changes", () => {
    const { result, rerender } = renderHook(
      ({ initial }: { initial: File[] }) => useComposerAttachments({ initialFiles: initial }),
      { initialProps: { initial: [textFile()] } },
    );

    rerender({ initial: [pngFile(), videoFile()] });

    expect(result.current.files.map((f) => f.name)).toEqual(["notes.txt"]);
  });
});

describe("pasting files as chips into an editor", () => {
  it("adds placed files as they are, runs refused ones through the tray, and keeps rejections", () => {
    const editor = createFakeComposerSurface("");
    onTestFinished(() => {
      editor.unregister();
      editor.element.remove();
    });
    const shot = pngFile();
    const plan = pngFile("plan.png");
    const placed = pngFile("shot (2).png");
    const onAccepted = vi.fn();
    const onPasteChips = vi.fn(() => ({ placed: [placed], refused: [plan] }));
    const { result } = renderHook(() => useComposerAttachments({ onPasteChips, onAccepted }));
    const exe = new File(["x"], "setup.exe", { type: "application/x-msdownload" });
    const { event } = pasteEvent({ files: [shot, plan, exe] });
    act(() => result.current.onPaste({ ...event, currentTarget: editor } as never));

    expect(onPasteChips).toHaveBeenCalledExactlyOnceWith([shot, plan], editor, []);
    expect(result.current.files).toEqual([placed, plan]);
    expect(result.current.files[0]).toBe(placed);
    expect(onAccepted.mock.calls).toEqual([[[placed]], [[plan]]]);
    expect(result.current.attachmentError).toMatch(/setup\.exe/);
  });
});

describe("pasting into a textarea that is still mounted during an engine handoff", () => {
  it("attaches the file to the tray even when chips are requested", () => {
    const onPasteChips = vi.fn(() => ({ placed: [], refused: [] }));
    const { result } = renderHook(() => useComposerAttachments({ onPasteChips }));
    const shot = pngFile();
    act(() => result.current.onPaste(pasteEvent({ files: [shot] }).event));
    expect(onPasteChips).not.toHaveBeenCalled();
    expect(result.current.files).toEqual([shot]);
  });
});
