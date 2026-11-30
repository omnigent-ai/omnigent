import { cleanup, render, renderHook, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { SessionTasksView } from "@/hooks/useSessionTasks";
import { nativeTaskProgress } from "@/lib/sessionJournal";

import { useTasksPreviewPlacement } from "./ChatTasksPreview";
import { HeaderTasksPreview } from "./HeaderTasksPreview";

const layout = vi.hoisted(() => ({ floating: true, mobileHeader: false }));
const reads = vi.hoisted(() => ({ enabled: [] as boolean[] }));

vi.mock("./useFloatingPanes", () => ({ useFloatingPanesShown: () => layout.floating }));
vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: () => layout.mobileHeader,
}));
vi.mock("@/hooks/useSessionTasks", () => ({
  useSessionTasks: (_id: string, enabled: boolean): SessionTasksView => {
    reads.enabled.push(enabled);
    return {
      plan: null,
      progress: nativeTaskProgress(
        [{ content: "Find the race", status: "in_progress", activeForm: "Finding the race" }],
        true,
      ),
      native: true,
      journal: { entries: [] } as unknown as SessionTasksView["journal"],
      journalSupported: true,
      loading: false,
      sessionWorking: true,
      paused: null,
    };
  },
}));

afterEach(() => {
  cleanup();
  layout.floating = true;
  layout.mobileHeader = false;
  reads.enabled = [];
});

describe("useTasksPreviewPlacement", () => {
  it("puts the preview in the header only while the panes float and the header is the desktop one", () => {
    expect(renderHook(useTasksPreviewPlacement).result.current).toBe("header");
    // A 768–1180px browser: the panes float, but the header has its mobile layout.
    layout.mobileHeader = true;
    expect(renderHook(useTasksPreviewPlacement).result.current).toBe("thread");
    layout.floating = false;
    layout.mobileHeader = false;
    expect(renderHook(useTasksPreviewPlacement).result.current).toBe("thread");
  });
});

describe("HeaderTasksPreview", () => {
  it("shows the tasks in the header while the panes float", () => {
    render(<HeaderTasksPreview conversationId="c" />);
    expect(screen.getByTestId("tasks-preview")).toHaveTextContent("Tasks0/1·Finding the race");
  });

  it("leaves the preview to the thread, and reads no tasks, without floating panes", () => {
    layout.floating = false;
    const { container } = render(<HeaderTasksPreview conversationId="c" />);
    expect(container.firstChild).toBeNull();
    expect(reads.enabled).toEqual([]);
  });

  it("leaves the preview to the thread, and reads no tasks, where the header has its mobile layout", () => {
    layout.mobileHeader = true;
    const { container } = render(<HeaderTasksPreview conversationId="c" />);
    expect(container.firstChild).toBeNull();
    expect(reads.enabled).toEqual([]);
  });
});
