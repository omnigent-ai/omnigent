import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useMainSession } from "@/hooks/useMainSession";

import { MainSessionNavLink } from "./MainSessionNavLink";

vi.mock("@/hooks/useMainSession", () => ({ useMainSession: vi.fn() }));

function setMainSession(state: { session_id: string | null } | undefined) {
  vi.mocked(useMainSession).mockReturnValue({
    available: state !== undefined,
    state,
  } as unknown as ReturnType<typeof useMainSession>);
}

function renderAt(path: string) {
  render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/c/:conversationId" element={<MainSessionNavLink />} />
        <Route path="*" element={<MainSessionNavLink />} />
      </Routes>
    </MemoryRouter>,
  );
}

const row = () => screen.queryByTestId("main-session-nav");

describe("MainSessionNavLink", () => {
  afterEach(cleanup);

  it("is hidden where the server doesn't offer Main", () => {
    setMainSession(undefined);
    renderAt("/");
    expect(row()).toBeNull();
  });

  it("opens the setup page before the viewer has a Main session", () => {
    setMainSession({ session_id: null });
    renderAt("/main");
    expect(row()).toHaveAttribute("href", "/main");
    expect(row()).toHaveAttribute("aria-current", "page");
  });

  it("isn't marked on a project page that happens to be named main", () => {
    setMainSession({ session_id: null });
    renderAt("/projects/main");
    expect(row()).not.toHaveAttribute("aria-current");
  });

  it("opens the Main session and marks it while it is open", () => {
    setMainSession({ session_id: "conv_main" });
    renderAt("/c/conv_main");
    expect(row()).toHaveAttribute("href", "/c/conv_main");
    expect(row()).toHaveAttribute("aria-current", "page");
    cleanup();
    renderAt("/c/conv_other");
    expect(row()).not.toHaveAttribute("aria-current");
  });
});
