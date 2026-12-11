import { cleanup, fireEvent, render, screen } from "@testing-library/react";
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
  FullSessionChat: ({ sessionId }: { sessionId: string }) => <p>Chat {sessionId}</p>,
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

  fireEvent.click(screen.getByRole("button", { name: "Close panel" }));
  expect(onClose).toHaveBeenCalledOnce();
});
