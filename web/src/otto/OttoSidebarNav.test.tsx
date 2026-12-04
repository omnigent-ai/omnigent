import { screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { type OttoStatus, getOttoStatus, openOtto } from "./ottoApi";
import { OttoSidebarNav } from "./OttoSidebarNav";
import { renderWithOtto } from "./testUtils";
import type * as OttoApiModule from "./ottoApi";

vi.mock("./ottoApi", async (importOriginal) => ({
  ...(await importOriginal<typeof OttoApiModule>()),
  getOttoStatus: vi.fn(),
  openOtto: vi.fn(),
}));

afterEach(() => vi.clearAllMocks());

function status(overrides: Partial<OttoStatus> = {}): OttoStatus {
  return {
    sessionId: "s1",
    state: "ready",
    offlineReason: null,
    needsYouCount: 0,
    unread: false,
    unreadItemId: null,
    unreadPreview: null,
    firstRun: false,
    ...overrides,
  };
}

describe("Otto in the sidebar", () => {
  it("opens /otto and shows Otto's own count and unread dot", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status({ needsYouCount: 3, unread: true }));
    renderWithOtto(<OttoSidebarNav />);

    const link = screen.getByRole("link", { name: /Otto/ });
    expect(link).toHaveAttribute("href", "/otto");
    expect(await screen.findByLabelText("3 items need you")).toHaveTextContent("3");
    expect(screen.getByRole("img", { name: "New message from Otto" })).toBeInTheDocument();
  });

  it("shows the count without creating Otto for someone who never opened it", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(
      status({ sessionId: null, state: "not_started", needsYouCount: 2, firstRun: true }),
    );
    renderWithOtto(<OttoSidebarNav />);
    expect(await screen.findByLabelText("2 items need you")).toHaveTextContent("2");
    expect(openOtto).not.toHaveBeenCalled();
  });

  it("shows no count when nothing needs the person", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status());
    renderWithOtto(<OttoSidebarNav />);
    await vi.waitFor(() => expect(getOttoStatus).toHaveBeenCalled());
    expect(screen.queryByLabelText(/needs? you/)).toBeNull();
    expect(screen.queryByTestId("otto-unread-dot")).toBeNull();
  });

  it("is the current page on /otto, and the mascot blinks while Otto works", async () => {
    vi.mocked(getOttoStatus).mockResolvedValue(status({ state: "working" }));
    const { container } = renderWithOtto(<OttoSidebarNav />, { path: "/otto" });
    expect(screen.getByRole("link", { name: /Otto/ })).toHaveAttribute("aria-current", "page");
    await vi.waitFor(() => expect(container.querySelector("svg.otto-working")).not.toBeNull());
  });

  it("shows nothing until the server offers Otto", () => {
    renderWithOtto(<OttoSidebarNav />, { info: SERVER_INFO_OFFLINE_FALLBACK });
    expect(screen.queryByRole("link", { name: /Otto/ })).toBeNull();
    expect(getOttoStatus).not.toHaveBeenCalled();
  });
});
