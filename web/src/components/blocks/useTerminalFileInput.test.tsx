import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { TerminalFileSender } from "@/lib/terminalFileStaging";
import { askTerminalLocalPaths, type TerminalLocalPathsAnswer } from "@/lib/terminalLocalPaths";
import { type TerminalDropTarget, useTerminalFileInput } from "./useTerminalFileInput";

vi.mock("sonner", () => ({ toast: { info: vi.fn(), loading: vi.fn(), dismiss: vi.fn() } }));
vi.mock("@/lib/terminalLocalPaths", () => ({ askTerminalLocalPaths: vi.fn() }));

/** A terminal pane inside a chat surface: the surface takes drops, the engine's input takes pastes. */
function Harness({
  enabled,
  readOnly = false,
  onSurfaceDrop,
  onEnginePaste,
  localPathsAvailable,
  dropTarget,
}: {
  enabled: boolean;
  readOnly?: boolean;
  onSurfaceDrop: () => void;
  onEnginePaste: () => void;
  localPathsAvailable?: boolean;
  dropTarget?: () => TerminalDropTarget | null;
}) {
  const [pane, setPane] = useState<HTMLDivElement | null>(null);
  const [surface, setSurface] = useState<HTMLDivElement | null>(null);
  const dragActive = useTerminalFileInput({
    pane,
    enabled,
    readOnly,
    noticeId: "terminal-files",
    localPathsAvailable,
    dropTarget,
  });
  useEffect(() => {
    if (!surface) return;
    surface.addEventListener("drop", onSurfaceDrop);
    surface.addEventListener("dragenter", onSurfaceDrop);
    return () => {
      surface.removeEventListener("drop", onSurfaceDrop);
      surface.removeEventListener("dragenter", onSurfaceDrop);
    };
  }, [surface, onSurfaceDrop]);
  return (
    <div ref={setSurface}>
      <div ref={setPane} data-testid="pane">
        <textarea data-testid="engine-input" onPaste={onEnginePaste} />
      </div>
      <div data-testid="drag">{dragActive ? "active" : "idle"}</div>
      <textarea data-testid="composer" aria-label="composer" />
    </div>
  );
}

function screenshot(): File {
  return new File(["png"], "shot.png", { type: "image/png" });
}

/** A clipboard carrying `files` and, as a browser's Finder copy does, their name as text. */
function clipboard(files: File[], text = "") {
  return {
    items: files.map((item) => ({ kind: "file", getAsFile: () => item })),
    getData: (type: string) => (type === "text/plain" ? text : ""),
    types: text ? ["text/plain", "Files"] : ["Files"],
  };
}

function fileDrag(files: File[] = []) {
  return { types: ["Files"], files };
}

let onSurfaceDrop: ReturnType<typeof vi.fn<() => void>>;
let onEnginePaste: ReturnType<typeof vi.fn<() => void>>;

beforeEach(() => {
  onSurfaceDrop = vi.fn<() => void>();
  onEnginePaste = vi.fn<() => void>();
  vi.mocked(toast.info).mockClear();
});

afterEach(cleanup);

function renderHarness(enabled: boolean, readOnly = false) {
  render(
    <Harness
      enabled={enabled}
      readOnly={readOnly}
      onSurfaceDrop={onSurfaceDrop}
      onEnginePaste={onEnginePaste}
    />,
  );
}

describe("useTerminalFileInput", () => {
  it("takes a pasted file before the engine reads it, and says it wasn't added", () => {
    renderHarness(true);

    const delivered = fireEvent.paste(screen.getByTestId("engine-input"), {
      clipboardData: clipboard([screenshot()], "shot.png"),
    });

    expect(delivered).toBe(false);
    expect(onEnginePaste).not.toHaveBeenCalled();
    expect(toast.info).toHaveBeenCalledWith("Files can't be added to a terminal yet", {
      id: "terminal-files",
      description: "shot.png wasn't added. Attach it in the chat instead.",
    });
  });

  it("leaves a text paste to the engine", () => {
    renderHarness(true);

    const delivered = fireEvent.paste(screen.getByTestId("engine-input"), {
      clipboardData: clipboard([], "echo hi"),
    });

    expect(delivered).toBe(true);
    expect(onEnginePaste).toHaveBeenCalledTimes(1);
    expect(toast.info).not.toHaveBeenCalled();
  });

  // A spreadsheet's copy carries its cells as text beside an image of them.
  it("leaves a paste of text and an image to the engine", () => {
    renderHarness(true);

    const delivered = fireEvent.paste(screen.getByTestId("engine-input"), {
      clipboardData: clipboard([screenshot()], "cell one\tcell two"),
    });

    expect(delivered).toBe(true);
    expect(onEnginePaste).toHaveBeenCalledTimes(1);
    expect(toast.info).not.toHaveBeenCalled();
  });

  // Otherwise the file lands in the chat composer behind an agent terminal, or the browser opens it.
  it("claims a file drop so neither the chat surface nor the browser gets it", () => {
    renderHarness(true);
    const pane = screen.getByTestId("pane");

    fireEvent.dragEnter(pane, { dataTransfer: fileDrag() });
    expect(screen.getByTestId("drag").textContent).toBe("active");
    expect(fireEvent.dragOver(pane, { dataTransfer: fileDrag() })).toBe(false);
    const delivered = fireEvent.drop(pane, { dataTransfer: fileDrag([screenshot()]) });

    expect(delivered).toBe(false);
    expect(onSurfaceDrop).not.toHaveBeenCalled();
    expect(screen.getByTestId("drag").textContent).toBe("idle");
    expect(toast.info).toHaveBeenCalledTimes(1);
  });

  it("tells a viewer the terminal is view-only", () => {
    renderHarness(true, true);

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });

    expect(toast.info).toHaveBeenCalledWith("This terminal is view-only", {
      id: "terminal-files",
      description: "You can't type in it, so shot.png wasn't added.",
    });
  });

  // With the feature off the page adds no listener, so every gesture behaves as before.
  it("binds nothing when the feature is off", () => {
    renderHarness(false);

    const pasted = fireEvent.paste(screen.getByTestId("engine-input"), {
      clipboardData: clipboard([screenshot()], "shot.png"),
    });
    fireEvent.dragEnter(screen.getByTestId("pane"), { dataTransfer: fileDrag() });
    const overed = fireEvent.dragOver(screen.getByTestId("pane"), { dataTransfer: fileDrag() });
    const dropped = fireEvent.drop(screen.getByTestId("pane"), {
      dataTransfer: fileDrag([screenshot()]),
    });

    expect([pasted, overed, dropped]).toEqual([true, true, true]);
    expect(onEnginePaste).toHaveBeenCalledTimes(1);
    expect(onSurfaceDrop).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("drag").textContent).toBe("idle");
    expect(toast.info).not.toHaveBeenCalled();
  });

  it("stops taking files once the feature turns off", () => {
    const { rerender } = render(
      <Harness enabled onSurfaceDrop={onSurfaceDrop} onEnginePaste={onEnginePaste} />,
    );
    act(() => {
      rerender(
        <Harness enabled={false} onSurfaceDrop={onSurfaceDrop} onEnginePaste={onEnginePaste} />,
      );
    });

    fireEvent.paste(screen.getByTestId("engine-input"), {
      clipboardData: clipboard([screenshot()]),
    });

    expect(onEnginePaste).toHaveBeenCalledTimes(1);
    expect(toast.info).not.toHaveBeenCalled();
  });
});

describe("useTerminalFileInput with this machine's paths", () => {
  /** A terminal a drop binds to; `current.value` flips when its session, attach or host changes. */
  function boundTerminal(sessionHostId = "host_local") {
    const current = { value: true };
    const typed: string[] = [];
    let typeError: string | null = null;
    const target: TerminalDropTarget = {
      sessionHostId,
      hostIsThisMachine: sessionHostId === "host_local",
      isCurrent: () => current.value,
      type: (text, onResult) => {
        typed.push(text);
        onResult(typeError);
      },
    };
    return {
      target,
      current,
      typed,
      failTyping: (message: string) => {
        typeError = message;
      },
    };
  }

  function renderLocal(dropTarget: () => TerminalDropTarget | null, available = true) {
    return render(
      <Harness
        enabled
        onSurfaceDrop={onSurfaceDrop}
        onEnginePaste={onEnginePaste}
        localPathsAvailable={available}
        dropTarget={dropTarget}
      />,
    );
  }

  /** The shell's answer, released by the test; resolves the drop's pending lookup. */
  function deferredAnswer() {
    let release: (answer: TerminalLocalPathsAnswer) => void = () => {};
    vi.mocked(askTerminalLocalPaths).mockImplementation(
      () =>
        new Promise((resolve) => {
          release = resolve;
        }),
    );
    return (answer: TerminalLocalPathsAnswer) => act(async () => release(answer));
  }

  beforeEach(() => {
    vi.mocked(askTerminalLocalPaths).mockReset();
  });

  it("types a dropped item's path on the host the drop was bound to", async () => {
    const terminal = boundTerminal();
    const answer = deferredAnswer();
    renderLocal(() => terminal.target);
    const file = screenshot();

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([file]) });
    await answer({ kind: "type", input: "/Users/example/shot.png " });

    expect(askTerminalLocalPaths).toHaveBeenCalledWith([file], {
      sessionHostId: "host_local",
      signal: expect.any(AbortSignal),
    });
    expect(terminal.typed).toEqual(["/Users/example/shot.png "]);
    expect(toast.info).not.toHaveBeenCalled();
  });

  // The page's view may have moved to another session; only the bound terminal may get the path.
  it("types nothing, and says so, when the bound terminal changed before the answer", async () => {
    const terminal = boundTerminal();
    const answer = deferredAnswer();
    renderLocal(() => terminal.target);

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });
    terminal.current.value = false;
    await answer({ kind: "type", input: "/Users/example/shot.png " });

    expect(terminal.typed).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith("The drop stopped", expect.anything());
  });

  /** Each drop's own answer, released by the test in any order. */
  function deferredAnswers() {
    const releases: ((answer: TerminalLocalPathsAnswer) => void)[] = [];
    vi.mocked(askTerminalLocalPaths).mockImplementation(
      () =>
        new Promise((resolve) => {
          releases.push(resolve);
        }),
    );
    return (index: number, answer: TerminalLocalPathsAnswer) =>
      act(async () => releases[index](answer));
  }

  // Native terminals type drops in the order they land, however long each lookup takes.
  it("types overlapping drops in the order they landed", async () => {
    const terminal = boundTerminal();
    const answer = deferredAnswers();
    renderLocal(() => terminal.target);
    const pane = screen.getByTestId("pane");

    fireEvent.drop(pane, { dataTransfer: fileDrag([screenshot()]) });
    fireEvent.drop(pane, { dataTransfer: fileDrag([screenshot()]) });
    await answer(1, { kind: "type", input: "/Users/example/second.png " });
    expect(terminal.typed).toEqual([]);
    await answer(0, { kind: "type", input: "/Users/example/first.png " });

    expect(terminal.typed).toEqual(["/Users/example/first.png ", "/Users/example/second.png "]);
  });

  it("types a later drop once an earlier one is refused", async () => {
    const terminal = boundTerminal();
    const answer = deferredAnswers();
    renderLocal(() => terminal.target);
    const pane = screen.getByTestId("pane");

    fireEvent.drop(pane, { dataTransfer: fileDrag([screenshot()]) });
    fireEvent.drop(pane, { dataTransfer: fileDrag([screenshot()]) });
    await answer(1, { kind: "type", input: "/Users/example/second.png " });
    await answer(0, { kind: "unsafe-name" });

    expect(terminal.typed).toEqual(["/Users/example/second.png "]);
  });

  it("keeps today's notice for a session on another machine that can't take files", async () => {
    const terminal = boundTerminal("host_remote");
    renderLocal(() => terminal.target);

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });
    await act(async () => {});

    expect(askTerminalLocalPaths).not.toHaveBeenCalled();
    expect(terminal.typed).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith(
      "Files can't be added to a terminal yet",
      expect.anything(),
    );
  });

  it.each([
    ["unsafe-name", "This name can't be typed safely"],
    ["abandoned", "The drop stopped"],
    ["failed", "Couldn't add the dropped items"],
  ] as const)("says why a %s answer typed nothing", async (kind, title) => {
    const terminal = boundTerminal();
    const answer = deferredAnswer();
    renderLocal(() => terminal.target);

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });
    await answer({ kind });

    expect(terminal.typed).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith(title, expect.anything());
  });

  // The lookup can take a moment; by then the user may be typing elsewhere.
  it("types nothing, and says so, when focus moved out of the terminal before the answer", async () => {
    const terminal = boundTerminal();
    const answer = deferredAnswer();
    renderLocal(() => terminal.target);

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });
    screen.getByTestId("composer").focus();
    await answer({ kind: "type", input: "/Users/example/shot.png " });

    expect(terminal.typed).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith("The drop stopped", expect.anything());
    expect(document.activeElement).toBe(screen.getByTestId("composer"));
  });

  it("still types when focus moved into the terminal itself", async () => {
    const terminal = boundTerminal();
    const answer = deferredAnswer();
    renderLocal(() => terminal.target);
    screen.getByTestId("composer").focus();

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });
    screen.getByTestId("engine-input").focus();
    await answer({ kind: "type", input: "/Users/example/shot.png " });

    expect(terminal.typed).toEqual(["/Users/example/shot.png "]);
  });

  it("types nothing when the terminal's pane is hidden before the answer", async () => {
    const terminal = boundTerminal();
    const answer = deferredAnswer();
    renderLocal(() => terminal.target);
    const pane = screen.getByTestId("pane");

    fireEvent.drop(pane, { dataTransfer: fileDrag([screenshot()]) });
    Object.defineProperty(pane, "checkVisibility", { value: () => false, configurable: true });
    await answer({ kind: "type", input: "/Users/example/shot.png " });

    expect(terminal.typed).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith("The drop stopped", expect.anything());
  });

  it("types nothing when the page is hidden before the answer", async () => {
    const terminal = boundTerminal();
    const answer = deferredAnswer();
    renderLocal(() => terminal.target);

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    try {
      await answer({ kind: "type", input: "/Users/example/shot.png " });
    } finally {
      visibility.mockRestore();
    }

    expect(terminal.typed).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith("The drop stopped", expect.anything());
  });

  it("says the drop failed when the terminal refuses the typed paths", async () => {
    const terminal = boundTerminal();
    terminal.failTyping("The shell is not connected. Nothing was sent.");
    const answer = deferredAnswer();
    renderLocal(() => terminal.target);

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });
    await answer({ kind: "type", input: "/Users/example/shot.png " });

    expect(toast.info).toHaveBeenCalledWith("Couldn't add the dropped items", expect.anything());
  });

  it("asks nothing in a shell that can't answer paths", () => {
    const terminal = boundTerminal();
    renderLocal(() => terminal.target, false);

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });

    expect(askTerminalLocalPaths).not.toHaveBeenCalled();
    expect(toast.info).toHaveBeenCalledWith(
      "Files can't be added to a terminal yet",
      expect.anything(),
    );
  });

  it("asks nothing while the terminal can't take typing", () => {
    renderLocal(() => null);

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });

    expect(askTerminalLocalPaths).not.toHaveBeenCalled();
    expect(toast.info).toHaveBeenCalledWith(
      "Files can't be added to a terminal yet",
      expect.anything(),
    );
  });

  // A pasted file has no path the shell vouches for; only drops are typed.
  it("keeps the notice for pasted files", () => {
    const terminal = boundTerminal();
    renderLocal(() => terminal.target);

    fireEvent.paste(screen.getByTestId("engine-input"), {
      clipboardData: clipboard([screenshot()], "shot.png"),
    });

    expect(askTerminalLocalPaths).not.toHaveBeenCalled();
    expect(toast.info).toHaveBeenCalledWith(
      "Files can't be added to a terminal yet",
      expect.anything(),
    );
  });

  it("ends a pending drop, typing and saying nothing, when the terminal unmounts", async () => {
    const terminal = boundTerminal();
    const answer = deferredAnswer();
    const view = renderLocal(() => terminal.target);

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });
    const [, { signal }] = vi.mocked(askTerminalLocalPaths).mock.calls[0];
    view.unmount();
    await answer({ kind: "type", input: "/Users/example/shot.png " });

    expect(signal.aborted).toBe(true);
    expect(terminal.typed).toEqual([]);
    expect(toast.info).not.toHaveBeenCalled();
  });
});

describe("useTerminalFileInput sending files to another computer", () => {
  type Sent = Awaited<ReturnType<TerminalFileSender>>;

  /** A terminal elsewhere whose sends the test answers, one release per file. */
  function remoteTerminal() {
    const current = { value: true };
    const typed: string[] = [];
    const sends: { file: File; signal: AbortSignal; release: (sent: Sent) => void }[] = [];
    const send: TerminalFileSender = (file, guard) =>
      new Promise<Sent>((resolve, reject) => {
        guard.onUploadProgress(1, file.size);
        guard.signal.addEventListener("abort", () => reject(guard.signal.reason), { once: true });
        sends.push({ file, signal: guard.signal, release: resolve });
      });
    const target: TerminalDropTarget = {
      sessionHostId: "host_remote",
      hostIsThisMachine: false,
      isCurrent: () => current.value,
      type: (text, onResult) => {
        typed.push(text);
        onResult(null);
      },
      send,
    };
    const release = (index: number, sent: Sent) => act(async () => sends[index].release(sent));
    return { target, current, typed, sends, release };
  }

  function renderRemote(terminal: { target: TerminalDropTarget }, readOnly = false) {
    render(
      <Harness
        enabled
        readOnly={readOnly}
        onSurfaceDrop={onSurfaceDrop}
        onEnginePaste={onEnginePaste}
        localPathsAvailable
        dropTarget={() => terminal.target}
      />,
    );
  }

  const staged = (name: string): Sent => ({ ok: true, path: `/staged/drop/${name}` });

  /** Press Cancel on the latest progress notice. */
  async function pressCancel() {
    const options = vi.mocked(toast.loading).mock.calls.at(-1)?.[1] as unknown as {
      action: { onClick: () => void };
    };
    await act(async () => options.action.onClick());
  }

  beforeEach(() => {
    vi.mocked(askTerminalLocalPaths).mockReset();
    vi.mocked(toast.loading).mockClear();
    vi.mocked(toast.dismiss).mockClear();
  });

  it("sends a pasted screenshot and types its staged path", async () => {
    const terminal = remoteTerminal();
    renderRemote(terminal);
    const input = screen.getByTestId("engine-input");
    input.focus();

    const delivered = fireEvent.paste(input, { clipboardData: clipboard([screenshot()]) });
    await act(async () => {});
    expect(terminal.typed).toEqual([]);
    expect(toast.loading).toHaveBeenCalledWith(
      "Adding file",
      expect.objectContaining({ action: expect.objectContaining({ label: "Cancel" }) }),
    );
    await terminal.release(0, staged("shot.png"));

    expect(delivered).toBe(false);
    expect(onEnginePaste).not.toHaveBeenCalled();
    expect(terminal.typed).toEqual(["/staged/drop/shot.png "]);
    expect(toast.dismiss).toHaveBeenCalledWith(expect.stringMatching(/^terminal-files:send:/));
    expect(askTerminalLocalPaths).not.toHaveBeenCalled();
  });

  it("sends a drop's files one at a time and types every path once all arrived", async () => {
    const terminal = remoteTerminal();
    renderRemote(terminal);
    const first = new File(["a"], "a.png");
    const second = new File(["b"], "b b.png");

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([first, second]) });
    await act(async () => {});
    expect(terminal.sends.map((sent) => sent.file)).toEqual([first]);
    await terminal.release(0, staged("a.png"));
    expect(terminal.sends.map((sent) => sent.file)).toEqual([first, second]);
    await terminal.release(1, staged("b b.png"));

    expect(terminal.typed).toEqual(["/staged/drop/a.png /staged/drop/b\\ b.png "]);
  });

  it("refuses a dropped folder before sending anything", async () => {
    const terminal = remoteTerminal();
    renderRemote(terminal);
    const folder = new File([], "Some Folder");
    const dataTransfer = {
      ...fileDrag([folder]),
      items: [{ kind: "file", webkitGetAsEntry: () => ({ isDirectory: true }) }],
    };

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer });
    await act(async () => {});

    expect(terminal.sends).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith(
      "Folders can only be added to terminals on this computer",
      expect.anything(),
    );
  });

  it("refuses more than ten files before sending anything", async () => {
    const terminal = remoteTerminal();
    renderRemote(terminal);
    const files = Array.from({ length: 11 }, (_, index) => new File(["x"], `${index}.png`));

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag(files) });
    await act(async () => {});

    expect(terminal.sends).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith("Add up to 10 files at a time", expect.anything());
  });

  it("sends nothing from a view-only terminal", async () => {
    const terminal = remoteTerminal();
    renderRemote(terminal, true);

    fireEvent.paste(screen.getByTestId("engine-input"), {
      clipboardData: clipboard([screenshot()]),
    });
    await act(async () => {});

    expect(terminal.sends).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith("This terminal is view-only", expect.anything());
  });

  it("stops the send on Cancel and types nothing", async () => {
    const terminal = remoteTerminal();
    renderRemote(terminal);

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });
    await act(async () => {});
    await pressCancel();

    expect(terminal.sends[0].signal.aborted).toBe(true);
    expect(terminal.typed).toEqual([]);
    expect(toast.dismiss).toHaveBeenCalledWith(expect.stringMatching(/^terminal-files:send:/));
  });

  it("says the file may already be there when Cancel comes after its bytes went", async () => {
    const terminal = remoteTerminal();
    // Every byte sent, the runner's answer not back yet.
    terminal.target.send = (file, guard) =>
      new Promise((_resolve, reject) => {
        guard.onUploadProgress(file.size, file.size);
        guard.signal.addEventListener("abort", () => reject(guard.signal.reason), { once: true });
      });
    renderRemote(terminal);

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });
    await act(async () => {});
    await pressCancel();

    expect(terminal.typed).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith(
      "Cancelled",
      expect.objectContaining({
        description: expect.stringContaining("stay on the terminal's computer"),
      }),
    );
  });

  it("says files already sent stay there when Cancel comes after one arrived", async () => {
    const terminal = remoteTerminal();
    renderRemote(terminal);

    fireEvent.drop(screen.getByTestId("pane"), {
      dataTransfer: fileDrag([new File(["a"], "a.png"), new File(["b"], "b.png")]),
    });
    await act(async () => {});
    await terminal.release(0, staged("a.png"));
    await pressCancel();

    expect(terminal.typed).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith(
      "Cancelled",
      expect.objectContaining({
        description: expect.stringContaining("stay on the terminal's computer"),
      }),
    );
  });

  it("says what the server refused and types nothing", async () => {
    const terminal = remoteTerminal();
    renderRemote(terminal);

    fireEvent.drop(screen.getByTestId("pane"), { dataTransfer: fileDrag([screenshot()]) });
    await act(async () => {});
    await terminal.release(0, {
      ok: false,
      code: "sandbox_unsupported",
      message: "Files can't be added to this sandboxed terminal.",
    });

    expect(terminal.typed).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith(
      "Couldn't add to the terminal",
      expect.objectContaining({
        description: "shot.png wasn't added. Files can't be added to this sandboxed terminal.",
      }),
    );
  });

  // A terminal that went away gets no more files; lost focus only skips the typing.
  it.each([
    [
      "the terminal changed",
      (terminal: ReturnType<typeof remoteTerminal>) => {
        terminal.current.value = false;
      },
      ["shot.png"],
    ],
    [
      "the user moved to another field",
      () => {
        screen.getByLabelText("composer").focus();
      },
      ["shot.png", "b.png"],
    ],
  ])("types nothing when %s during the send", async (_case, change, sent) => {
    const terminal = remoteTerminal();
    renderRemote(terminal);
    screen.getByTestId("engine-input").focus();

    fireEvent.drop(screen.getByTestId("pane"), {
      dataTransfer: fileDrag([screenshot(), new File(["b"], "b.png")]),
    });
    await act(async () => {});
    change(terminal);
    await terminal.release(0, staged("shot.png"));
    if (terminal.sends.length > 1) await terminal.release(1, staged("b.png"));

    expect(terminal.sends.map((send) => send.file.name)).toEqual(sent);
    expect(terminal.typed).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith(
      "The drop stopped",
      expect.objectContaining({
        description: expect.stringContaining("Files already sent stay on the terminal's computer"),
      }),
    );
  });

  it("types a paste sent first before a later drop that answered sooner", async () => {
    const terminal = remoteTerminal();
    renderRemote(terminal);
    const input = screen.getByTestId("engine-input");
    input.focus();

    fireEvent.paste(input, { clipboardData: clipboard([screenshot()]) });
    fireEvent.drop(screen.getByTestId("pane"), {
      dataTransfer: fileDrag([new File(["b"], "b.png")]),
    });
    await act(async () => {});
    // The second gesture waits its turn: nothing of it is sent before the first settles.
    expect(terminal.sends).toHaveLength(1);
    await terminal.release(0, staged("shot.png"));
    await terminal.release(1, staged("b.png"));

    expect(terminal.typed).toEqual(["/staged/drop/shot.png ", "/staged/drop/b.png "]);
  });
});

describe("useTerminalFileInput notices and Cancel across queued sends", () => {
  type Sent = Awaited<ReturnType<TerminalFileSender>>;

  function terminalElsewhere(hostIsThisMachine: boolean | null = false) {
    const typed: string[] = [];
    const sends: { file: File; signal: AbortSignal; release: (sent: Sent) => void }[] = [];
    const target: TerminalDropTarget = {
      sessionHostId: "host_remote",
      hostIsThisMachine,
      isCurrent: () => true,
      type: (text, onResult) => {
        typed.push(text);
        onResult(null);
      },
      send: (file, guard) =>
        new Promise<Sent>((resolve, reject) => {
          guard.onUploadProgress(0, file.size);
          guard.signal.addEventListener("abort", () => reject(guard.signal.reason), {
            once: true,
          });
          sends.push({ file, signal: guard.signal, release: resolve });
        }),
    };
    render(
      <Harness
        enabled
        onSurfaceDrop={onSurfaceDrop}
        onEnginePaste={onEnginePaste}
        localPathsAvailable
        dropTarget={() => target}
      />,
    );
    const release = (index: number, sent: Sent) => act(async () => sends[index].release(sent));
    return { typed, sends, release };
  }

  const drop = (name: string) =>
    fireEvent.drop(screen.getByTestId("pane"), {
      dataTransfer: fileDrag([new File(["x"], name)]),
    });

  beforeEach(() => {
    vi.mocked(askTerminalLocalPaths).mockReset();
    vi.mocked(toast.loading).mockClear();
    vi.mocked(toast.dismiss).mockClear();
  });

  // The desktop app hasn't said which host it is: a session here would get an upload of a local file.
  it("refuses a drop until it's known whether the session runs on this computer", async () => {
    const terminal = terminalElsewhere(null);

    drop("a.png");
    await act(async () => {});

    expect(terminal.sends).toEqual([]);
    expect(askTerminalLocalPaths).not.toHaveBeenCalled();
    expect(toast.info).toHaveBeenCalledWith(
      "The terminal isn't ready for drops yet",
      expect.objectContaining({ description: "a.png wasn't added. Drop it again in a moment." }),
    );
  });

  it("keeps a refused send's notice when a queued send starts", async () => {
    const terminal = terminalElsewhere();

    drop("a.png");
    drop("b.png");
    await act(async () => {});
    await terminal.release(0, { ok: false, code: "terminal_quota", message: "Too many." });

    const refusal = vi
      .mocked(toast.info)
      .mock.calls.find(([title]) => title === "Couldn't add to the terminal");
    const nextProgress = vi.mocked(toast.loading).mock.calls.at(-1);
    expect(terminal.sends.map((sent) => sent.file.name)).toEqual(["a.png", "b.png"]);
    expect(refusal?.[1]?.id).toBeDefined();
    expect(nextProgress?.[1]?.id).toBeDefined();
    expect(nextProgress?.[1]?.id).not.toBe(refusal?.[1]?.id);
  });

  it("stops the queued sends too when Cancel is pressed", async () => {
    const terminal = terminalElsewhere();

    drop("a.png");
    drop("b.png");
    await act(async () => {});
    const options = vi.mocked(toast.loading).mock.calls.at(-1)?.[1] as unknown as {
      action: { onClick: () => void };
    };
    await act(async () => options.action.onClick());

    expect(terminal.sends.map((sent) => sent.file.name)).toEqual(["a.png"]);
    expect(terminal.sends[0].signal.aborted).toBe(true);
    expect(terminal.typed).toEqual([]);
  });

  it("says a file sent before a refusal stays on the terminal's computer", async () => {
    const terminal = terminalElsewhere();

    fireEvent.drop(screen.getByTestId("pane"), {
      dataTransfer: fileDrag([new File(["a"], "a.png"), new File(["b"], "b.png")]),
    });
    await act(async () => {});
    await terminal.release(0, { ok: true, path: "/staged/drop/a.png" });
    await terminal.release(1, { ok: false, code: "terminal_quota", message: "Too many." });

    expect(terminal.typed).toEqual([]);
    expect(toast.info).toHaveBeenCalledWith(
      "Couldn't add to the terminal",
      expect.objectContaining({
        description:
          "a.png and b.png weren't added. Too many. Files already sent stay on the terminal's computer until the terminal closes.",
      }),
    );
  });
});
