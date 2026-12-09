import { render, screen } from "@testing-library/react";
import { Component, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { CodeViewerProps } from "./CodeViewer";
import { LazyCodeViewer, loadCodeViewer, resetCodeViewerLoad } from "./LazyCodeViewer";

vi.mock("./CodeViewer", () => ({
  CodeViewer: ({ path }: { path: string }) => <div data-testid="code-viewer">{path}</div>,
}));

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

afterEach(() => {
  resetCodeViewerLoad();
});

describe("LazyCodeViewer", () => {
  it("shows the viewer's loading state until its code loads, then the viewer", async () => {
    render(<LazyCodeViewer {...props} />);
    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(await screen.findByTestId("code-viewer")).toHaveTextContent("notes.md");
    expect(screen.queryByText("Loading…")).not.toBeInTheDocument();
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
