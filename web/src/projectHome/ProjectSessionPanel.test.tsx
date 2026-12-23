import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { ProjectSessionPanel } from "./ProjectSessionPanel";

vi.mock("@/hooks/useSession", async (importOriginal) => ({
  sessionQueryOptions: (await importOriginal<{ sessionQueryOptions: unknown }>())
    .sessionQueryOptions,
  useSession: () => ({ session: { title: "Stored session title" } }),
}));
vi.mock("@/components/chat/FullSessionChat", () => ({
  FullSessionChat: ({
    sessionId,
    transcriptTopInset,
  }: {
    sessionId: string;
    transcriptTopInset?: string;
  }) => (
    <p data-testid="chat" data-top-inset={transcriptTopInset ?? ""}>
      Chat {sessionId}
    </p>
  ),
}));

afterEach(cleanup);

it("labels a Lead panel while expanding the same session", () => {
  const onClose = vi.fn();
  render(
    <MemoryRouter>
      <TooltipProvider>
        <ProjectSessionPanel sessionId="lead-1" panelTitle="Lead" onClose={onClose} />
      </TooltipProvider>
    </MemoryRouter>,
  );

  expect(screen.getByRole("region", { name: "Lead" })).toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Lead" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open full session" })).toHaveAttribute(
    "href",
    "/c/lead-1",
  );
  expect(screen.getByText("Chat lead-1")).toBeInTheDocument();

  // With no earlier chat in the panel there's nothing to go back to.
  expect(screen.queryByRole("button", { name: /^Back/ })).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "Close panel" }));
  expect(onClose).toHaveBeenCalledOnce();
});

it("offers Back to the chat the panel showed before, in its header", () => {
  const onBack = vi.fn();
  render(
    <MemoryRouter>
      <TooltipProvider>
        <ProjectSessionPanel
          sessionId="designer-1"
          panelTitle="Designer"
          back={{ label: "Back to Lead", onBack }}
          onClose={vi.fn()}
        />
      </TooltipProvider>
    </MemoryRouter>,
  );

  const header = screen.getByRole("heading", { name: "Designer" }).parentElement!;
  fireEvent.click(within(header).getByRole("button", { name: "Back to Lead" }));
  expect(onBack).toHaveBeenCalledOnce();
});

it.each([
  ["without a notice, the transcript scrolls under the header", undefined, "2.75rem"],
  ["with a notice, the transcript starts below it", <p key="n">Set up</p>, ""],
] as const)("%s", (_case, notice, inset) => {
  render(
    <MemoryRouter>
      <TooltipProvider>
        <ProjectSessionPanel
          sessionId="lead-1"
          panelTitle="Lead"
          notice={notice}
          onClose={vi.fn()}
        />
      </TooltipProvider>
    </MemoryRouter>,
  );

  expect(screen.getByTestId("chat")).toHaveAttribute("data-top-inset", inset);
  expect(screen.queryByText("Set up") !== null).toBe(notice !== undefined);
});
