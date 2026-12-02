import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { FileRowTooltip } from "./FileRowTooltip";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

function renderTooltip() {
  return render(
    <TooltipProvider delayDuration={0}>
      <FileRowTooltip
        path="src/deep/app.ts"
        status="modified"
        linesAdded={18}
        linesRemoved={6}
        modifiedAt={1_700_000_000}
        bytes={2048}
      >
        <button type="button">app.ts</button>
      </FileRowTooltip>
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

  it("closes when its scroll container moves", async () => {
    renderTooltip();
    fireEvent.focus(screen.getByRole("button", { name: "app.ts" }));
    expect(await screen.findByRole("tooltip")).toBeInTheDocument();

    fireEvent.scroll(document);

    await waitFor(() => expect(screen.queryByRole("tooltip")).not.toBeInTheDocument());
  });
});
