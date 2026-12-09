import { render, screen } from "@testing-library/react";
import { Component, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type * as CodeViewerExports from "./CodeViewer";
import type { CodeViewerProps } from "./CodeViewer";
import { LazyCodeViewer, loadCodeViewer, resetCodeViewerLoad } from "./LazyCodeViewer";

const viewerEffects = vi.hoisted(() => [] as string[]);

vi.mock("./CodeViewer", async () => {
  const { useEffect } = await import("react");
  return {
    CodeViewer: ({ path }: { path: string }) => {
      useEffect(() => {
        viewerEffects.push(path);
      }, [path]);
      return <div data-testid="code-viewer">{path}</div>;
    },
  };
});

class ErrorCatcher extends Component<{ children: ReactNode }, { message: string | null }> {
  override state = { message: null };
  static getDerivedStateFromError(error: Error) {
    return { message: error.message };
  }
  override render() {
    return this.state.message ? <p role="alert">{this.state.message}</p> : this.props.children;
  }
}

const props = { path: "notes.md" } as CodeViewerProps;
const reactTestEnvironment = globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean };

afterEach(() => {
  resetCodeViewerLoad();
  viewerEffects.length = 0;
  vi.restoreAllMocks();
});

describe("LazyCodeViewer", () => {
  it("shows the viewer's loading state until its code loads, then the viewer", async () => {
    render(<LazyCodeViewer {...props} />);
    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(await screen.findByTestId("code-viewer")).toHaveTextContent("notes.md");
    expect(screen.queryByText("Loading…")).not.toBeInTheDocument();
  });

  it("commits the first viewer and runs its effects in the task its code arrives in", async () => {
    // TipTap destroys an editor that isn't committed right after rendering, so the first
    // viewer can't wait for React's scheduler once its code has loaded.
    let finishLoad!: (module: typeof CodeViewerExports) => void;
    const load = loadCodeViewer(
      () =>
        new Promise((resolve) => {
          finishLoad = resolve;
        }),
    );
    render(<LazyCodeViewer {...props} />);
    expect(screen.getByText("Loading…")).toBeInTheDocument();
    const actEnvironment = reactTestEnvironment.IS_REACT_ACT_ENVIRONMENT;
    // Outside act(), so React schedules as it does in the browser.
    reactTestEnvironment.IS_REACT_ACT_ENVIRONMENT = false;
    try {
      finishLoad(await import("./CodeViewer"));
      await load;
      await Promise.resolve();
      expect(viewerEffects).toEqual(["notes.md"]);
      expect(screen.getByTestId("code-viewer")).toBeInTheDocument();
    } finally {
      reactTestEnvironment.IS_REACT_ACT_ENVIRONMENT = actEnvironment;
    }
  });

  it("shows a viewer at once when an earlier one already loaded the code", async () => {
    await loadCodeViewer();
    render(<LazyCodeViewer {...props} />);
    expect(screen.getByTestId("code-viewer")).toHaveTextContent("notes.md");
  });

  it("hands a failed load to the error boundary, and the next viewer loads again", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const failed = loadCodeViewer(() => Promise.reject(new Error("chunk missing")));
    failed.catch(() => {});
    const view = render(
      <ErrorCatcher>
        <LazyCodeViewer {...props} />
      </ErrorCatcher>,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("chunk missing");
    view.unmount();

    render(<LazyCodeViewer {...props} />);
    expect(await screen.findByTestId("code-viewer")).toBeInTheDocument();
  });
});
