// Rules deep links must survive navigation and provide usable clipboard feedback.
import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { Toaster, toast } from "sonner";
import { afterEach, expect, it, vi } from "vitest";
import { factoryKeys, type FactorySettings } from "@/lib/factoryApi";
import { LEVEL_READ } from "@/lib/permissionsApi";
import { FactoryProjectRules } from "./FactoryProjectRules";

const projectId = "project-rules";
const projectPath = "/projects/Example";
const settings: FactorySettings = {
  enabled: true,
  mandate: "Example instructions",
  stages: { stages: [] },
  permission_level: LEVEL_READ,
};
const execCommandDescriptor = Object.getOwnPropertyDescriptor(document, "execCommand");

afterEach(() => {
  toast.dismiss();
  vi.unstubAllGlobals();
  if (execCommandDescriptor) {
    Object.defineProperty(document, "execCommand", execCommandDescriptor);
  } else {
    delete (document as { execCommand?: unknown }).execCommand;
  }
});

function Location() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname + location.search}</output>;
}

function renderRules(search: string) {
  const client = new QueryClient();
  client.setQueryData([...factoryKeys.identities(projectId), "rules"], {
    pages: [{ data: [], next_cursor: null }],
    pageParams: [null],
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`${projectPath}?tab=rules&${search}`]}>
        <FactoryProjectRules
          projectId={projectId}
          settings={settings}
          active
          owner={false}
          onMandate={() => undefined}
          onShare={() => undefined}
          onTeam={() => undefined}
        />
        <Location />
        <Toaster />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

// Old bookmarks and unrelated panel state can break despite correct-looking section links.
it("opens legacy Project tools links as Advanced and preserves query parameters", () => {
  renderRules("rules_section=tools&ticket=ticket-1&chat=chat-1&filter=needs+review");
  expect(screen.getByRole("link", { name: "Advanced" })).toHaveAttribute("aria-current", "page");
  expect(screen.getByRole("heading", { name: "Advanced" })).toBeVisible();
  fireEvent.click(screen.getByRole("link", { name: "Ownership & access" }));
  expect(screen.getByRole("heading", { name: "Ownership & access" })).toBeVisible();
  fireEvent.click(screen.getByRole("link", { name: "Mandate" }));
  const url = new URL(screen.getByTestId("location").textContent!, window.location.origin);
  expect(url.pathname).toBe(projectPath);
  expect(Object.fromEntries(url.searchParams)).toEqual({
    tab: "rules",
    ticket: "ticket-1",
    chat: "chat-1",
    filter: "needs review",
  });
});

// When both clipboard paths fail, keep the recovery URL instead of claiming success.
it.each([false, true])(
  "copies the access deep link with clipboard rejection=%s",
  async (reject) => {
    let copied = "";
    if (reject) {
      Object.defineProperty(document, "execCommand", { configurable: true, value: () => false });
    }
    vi.stubGlobal("navigator", {
      clipboard: {
        async writeText(value: string) {
          if (reject) throw new Error("Clipboard permission denied");
          copied = value;
        },
      },
    });
    renderRules("rules_section=people&ticket=ticket-1&chat=chat-1");
    fireEvent.click(screen.getByRole("button", { name: "Copy URL" }));
    const message = await screen.findByText(reject ? "Couldn't copy the link" : "Link copied");
    const url = new URL(
      reject ? within(message.closest("li")!).getByText(/https?:/).textContent! : copied,
    );
    expect(url.origin).toBe(window.location.origin);
    expect(url.pathname).toBe(projectPath);
    expect(Object.fromEntries(url.searchParams)).toEqual({ tab: "rules", rules_section: "people" });
    expect(screen.queryByText(reject ? "Link copied" : "Couldn't copy the link")).toBeNull();
  },
);
