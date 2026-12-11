import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { FileRowTooltip } from "./FileRowTooltip";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

function renderTooltip(names = ["app.ts"]) {
  return render(
    <TooltipProvider>
      <section aria-label="Files">
        {names.map((name) => (
          <FileRowTooltip
            key={name}
            path={`src/deep/${name}`}
            status="modified"
            linesAdded={18}
            linesRemoved={6}
            modifiedAt={1_700_000_000}
            bytes={2048}
          >
            <button type="button">{name}</button>
          </FileRowTooltip>
        ))}
      </section>
      <section aria-label="Chat" />
    </TooltipProvider>,
  );
}

describe("FileRowTooltip", () => {
  it("describes the focused row with its metadata and dismisses on Escape", async () => {
    vi.setSystemTime(1_700_000_240_000);
    renderTooltip();

    const row = screen.getByRole("button", { name: "app.ts" });
    fireEvent.focus(row);

    const tooltip = await screen.findByRole("tooltip");
    expect(row).toHaveAttribute("aria-describedby", tooltip.id);
    expect(tooltip).toHaveAttribute("data-noninteractive-tooltip");
    expect(tooltip).toHaveTextContent("src/deep/app.ts");
    expect(tooltip).toHaveTextContent("Modified · +18 −6 · 2.0 KB");
    const relative = new Intl.RelativeTimeFormat().format(-4, "minute");
    const absolute = new Date(1_700_000_000_000).toLocaleString();
    expect(tooltip).toHaveTextContent(`Edited ${relative} · ${absolute}`);

    fireEvent.keyDown(row, { key: "Escape" });
    await waitFor(() => expect(row).not.toHaveAttribute("aria-describedby"));
  });

  it("waits 600 ms on first hover and opens the adjacent row immediately", async () => {
    vi.useFakeTimers();
    renderTooltip(["app.ts", "util.ts"]);
    const first = screen.getByRole("button", { name: "app.ts" });
    const next = screen.getByRole("button", { name: "util.ts" });

    fireEvent.pointerMove(first, { pointerType: "mouse" });
    await act(() => vi.advanceTimersByTimeAsync(599));
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(screen.getByRole("tooltip")).toHaveTextContent("src/deep/app.ts");

    fireEvent.pointerLeave(first, { relatedTarget: next });
    fireEvent.pointerMove(next, { pointerType: "mouse" });
    expect(screen.getByRole("tooltip")).toHaveTextContent("src/deep/util.ts");
  });

  it("stays open on sibling scroll and closes when the file list scrolls", async () => {
    renderTooltip();
    fireEvent.focus(screen.getByRole("button", { name: "app.ts" }));
    expect(await screen.findByRole("tooltip")).toBeInTheDocument();

    fireEvent.scroll(screen.getByRole("region", { name: "Chat" }));
    expect(screen.getByRole("tooltip")).toBeInTheDocument();
    fireEvent.scroll(screen.getByRole("region", { name: "Files" }));

    await waitFor(() => expect(screen.queryByRole("tooltip")).not.toBeInTheDocument());
  });
});
