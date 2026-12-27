// Guards which page moves an open from the Spaces menu may make, and its phone fallback.
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { Link, useNavigate } from "@/lib/routing";
import { startSpaceOpen } from "./openSpace";
import { renderWithSpaces, spaceFixture } from "./testUtils";
import { useOpenSpaceInPlace } from "./useOpenSpaceInPlace";

vi.mock("./openSpace", () => ({ startSpaceOpen: vi.fn() }));
vi.mock("@/hooks/useIsMobileViewport", () => ({ useIsMobileViewport: vi.fn(() => false) }));

afterEach(() => {
  vi.clearAllMocks();
  vi.mocked(useIsMobileViewport).mockReturnValue(false);
});

function Opener() {
  const { open } = useOpenSpaceInPlace();
  const navigate = useNavigate();
  return (
    <>
      <button type="button" onClick={() => open(spaceFixture({ id: "board" }))}>
        Open board
      </button>
      <Link to="/c/elsewhere">Elsewhere</Link>
      <button type="button" onClick={() => navigate(-1)}>
        Back
      </button>
    </>
  );
}

describe("an open from the Spaces menu, after its own move", () => {
  // The open as it runs: the move it asks for, and whether it is still wanted.
  async function startOpen() {
    vi.mocked(startSpaceOpen).mockReturnValue({
      atKnownSession: true,
      done: new Promise(() => {}),
    });
    renderWithSpaces(<Opener />, { path: "/c/another" });
    fireEvent.click(screen.getByRole("button", { name: "Open board" }));
    await waitFor(() => expect(startSpaceOpen).toHaveBeenCalled());
    const [, move, options] = vi.mocked(startSpaceOpen).mock.calls[0];
    return { move, wanted: () => options.wanted?.() ?? true };
  }
  const location = () => screen.getByLabelText("location");

  it("may move the page again: the server naming another session replaces its page", async () => {
    const { move, wanted } = await startOpen();
    act(() => move("/c/session-a"));
    expect(location()).toHaveTextContent("/c/session-a?space=board");
    expect(wanted()).toBe(true);
    act(() => move("/c/session-b"));
    expect(location()).toHaveTextContent("/c/session-b?space=board");
    expect(wanted()).toBe(true);
  });

  it("ends for good once the viewer leaves the page it moved to, even after Back", async () => {
    const { move, wanted } = await startOpen();
    act(() => move("/c/session-a"));
    fireEvent.click(screen.getByRole("link", { name: "Elsewhere" }));
    expect(wanted()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(location()).toHaveTextContent("/c/session-a?space=board");
    expect(wanted()).toBe(false);
    // A late correction changes nothing.
    act(() => move("/c/session-b"));
    expect(location()).toHaveTextContent("/c/session-a?space=board");
  });
});

it("opens a space's own page at once on a phone, where it fills the screen", () => {
  vi.mocked(useIsMobileViewport).mockReturnValue(true);
  renderWithSpaces(<Opener />, { path: "/c/another" });
  fireEvent.click(screen.getByRole("button", { name: "Open board" }));
  const location = screen.getByLabelText("location");
  expect(location).toHaveTextContent(/^\/space\/board$/);
  expect(location).toHaveAttribute("data-state", JSON.stringify({ inApp: true }));
  expect(startSpaceOpen).not.toHaveBeenCalled();
});
