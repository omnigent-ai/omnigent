import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import { copyText } from "@/lib/clipboard";
import {
  FactoryTicketNumberCopy,
  FactoryTicketNumberLabel,
  factoryTicketNumberLabel,
  factoryTicketNumberWithFallback,
} from "./FactoryTicketNumber";

vi.mock("@/lib/clipboard", () => ({ copyText: vi.fn(async () => {}) }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

afterEach(() => {
  cleanup();
  vi.mocked(copyText).mockReset();
  vi.mocked(copyText).mockResolvedValue(undefined);
  vi.mocked(toast.success).mockReset();
  vi.mocked(toast.error).mockReset();
});

describe("FactoryTicketNumber", () => {
  it("formats a number and preserves the existing fallback for a legacy ticket", () => {
    expect(factoryTicketNumberLabel(412)).toBe("T-412");
    expect(factoryTicketNumberLabel(null)).toBeNull();
    expect(factoryTicketNumberWithFallback(412, "Open")).toBe("T-412 · Open");
    expect(factoryTicketNumberWithFallback(undefined, "Open")).toBe("Open");
  });

  it("shows a number label only when one is assigned", () => {
    const view = render(<FactoryTicketNumberLabel number={10398} />);
    expect(screen.getByTestId("factory-ticket-number")).toHaveTextContent("T-10398");
    view.rerender(<FactoryTicketNumberLabel number={null} />);
    expect(view.container).toBeEmptyDOMElement();
  });

  it("copies the project-scoped number as text", async () => {
    render(<FactoryTicketNumberCopy number={412} />);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Copy T-412" })));
    expect(copyText).toHaveBeenCalledExactlyOnceWith("T-412");
    expect(toast.success).toHaveBeenCalledExactlyOnceWith("T-412 copied");
  });

  it("reports a blocked clipboard without inventing a short link", async () => {
    vi.mocked(copyText).mockRejectedValueOnce(new Error("Clipboard API not available"));
    render(<FactoryTicketNumberCopy number={412} />);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Copy T-412" })));
    expect(toast.error).toHaveBeenCalledExactlyOnceWith("Couldn’t copy T-412");
  });
});
