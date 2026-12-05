import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useTerminalFileInput } from "./useTerminalFileInput";

vi.mock("sonner", () => ({ toast: { info: vi.fn() } }));

/** A terminal pane inside a chat surface: the surface takes drops, the engine's input takes pastes. */
function Harness({
  enabled,
  readOnly = false,
  onSurfaceDrop,
  onEnginePaste,
}: {
  enabled: boolean;
  readOnly?: boolean;
  onSurfaceDrop: () => void;
  onEnginePaste: () => void;
}) {
  const [pane, setPane] = useState<HTMLDivElement | null>(null);
  const [surface, setSurface] = useState<HTMLDivElement | null>(null);
  const dragActive = useTerminalFileInput({ pane, enabled, readOnly, noticeId: "terminal-files" });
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
