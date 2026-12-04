import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { clearSessionDrafts, getSessionDraft, setSessionDraft } from "@/lib/sessionDrafts";

import { RolledOverLeadNotice } from "./RolledOverLeadNotice";

const navigate = vi.fn();
vi.mock("@/lib/routing", () => ({ useNavigate: () => navigate }));

describe("RolledOverLeadNotice", () => {
  afterEach(() => {
    cleanup();
    clearSessionDrafts();
    navigate.mockReset();
  });

  it("opens the current Lead and takes the unsent draft along", () => {
    setSessionDraft("old-lead", { text: "Ship the export first", files: [] });
    render(<RolledOverLeadNotice sessionId="old-lead" currentLeadId="new-lead" />);
    expect(screen.getByRole("status")).toHaveTextContent("This Lead was rolled over");
    expect(screen.getByRole("status")).toHaveTextContent("Your unsent draft goes with you.");
    fireEvent.click(screen.getByRole("button", { name: /Go to the current Lead/ }));
    expect(navigate).toHaveBeenCalledWith("/c/new-lead");
    expect(getSessionDraft("new-lead")?.text).toBe("Ship the export first");
    expect(getSessionDraft("old-lead")).toBeUndefined();
  });

  it("says nothing about a draft when there isn't one", () => {
    render(<RolledOverLeadNotice sessionId="quiet-lead" currentLeadId="new-lead" />);
    expect(screen.getByRole("status")).not.toHaveTextContent("draft");
  });
});
