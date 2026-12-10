// Ticket numbers copy the canonical ticket link with plain-text fallback and unchanged notices.
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Toaster, toast } from "sonner";
import { setOmnigentHostConfig } from "@/lib/host";
import { basenamedRouting, RoutingProvider } from "@/lib/routing";
import { CopyTicketLinkButton } from "./FactoryRelatedTickets";
import {
  FactoryTicketNumberCopy,
  FactoryTicketNumberLabel,
  factoryTicketNumberLabel,
  factoryTicketNumberWithFallback,
} from "./FactoryTicketNumber";

afterEach(() => {
  cleanup();
  toast.dismiss();
  vi.unstubAllGlobals();
  setOmnigentHostConfig({});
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

  it.each([null, undefined])("renders no copy button for a legacy number of %s", (number) => {
    render(
      <MemoryRouter>
        <FactoryTicketNumberCopy number={number} ticketId="ticket-1" projectId="project-1" />
      </MemoryRouter>,
    );
    expect(screen.queryByRole("button")).toBeNull();
  });

  it.each(["", "/proxy/app"])(
    "copies the same link as the link button under deployment base %s",
    async (basePath) => {
      window.__OMNIGENT_BASE_PATH__ = basePath;
      class FakeClipboardItem {
        items: Record<string, Blob>;
        constructor(items: Record<string, Blob>) {
          this.items = items;
        }
      }
      const write = vi.fn().mockResolvedValue(undefined);
      const writeText = vi.fn().mockResolvedValue(undefined);
      vi.stubGlobal("ClipboardItem", FakeClipboardItem);
      vi.stubGlobal("navigator", { clipboard: { write, writeText } });
      try {
        render(
          <MemoryRouter initialEntries={["/projects/Example?ticket=old&chat=old"]}>
            <FactoryTicketNumberCopy number={412} ticketId="ticket-1" projectId="project-1" />
            <CopyTicketLinkButton ticketId="ticket-1" projectId="project-1" number={412} />
            <Toaster />
          </MemoryRouter>,
        );
        await act(async () => fireEvent.click(screen.getByRole("button", { name: "Copy T-412" })));
        expect(await screen.findByText("T-412 copied")).toBeInTheDocument();
        await act(async () =>
          fireEvent.click(screen.getByRole("button", { name: "Copy link to ticket" })),
        );
        const url = `${window.location.origin}${basePath}/projects/project-1/T-412`;
        expect(writeText).toHaveBeenCalledExactlyOnceWith(url);
        expect(write).toHaveBeenCalledTimes(1);
        const [item] = write.mock.calls[0]![0] as FakeClipboardItem[];
        expect(await item!.items["text/plain"]!.text()).toBe("T-412");
        expect(await item!.items["text/html"]!.text()).toBe(`<a href="${url}">T-412</a>`);
      } finally {
        delete window.__OMNIGENT_BASE_PATH__;
      }
    },
  );

  // Relative host transforms must still yield absolute links, or pasted links lose their origin.
  it.each([
    ["absolute", 412],
    ["absolute", null],
    ["relative", 412],
    ["relative", null],
  ] as const)(
    "copies number %s/%s through the embedded prefix and host transform",
    async (kind, number) => {
      class FakeClipboardItem {
        items: Record<string, Blob>;
        constructor(items: Record<string, Blob>) {
          this.items = items;
        }
      }
      const write = vi.fn().mockResolvedValue(undefined);
      const writeText = vi.fn().mockResolvedValue(undefined);
      vi.stubGlobal("ClipboardItem", FakeClipboardItem);
      vi.stubGlobal("navigator", { clipboard: { write, writeText } });
      setOmnigentHostConfig({
        transformShareLink:
          kind === "absolute"
            ? (path) => `https://host.example/embed?host=1#${path}`
            : (path) => `/embed${path}?host=1`,
      });
      render(
        <RoutingProvider value={basenamedRouting("/mount")}>
          <MemoryRouter initialEntries={["/mount/projects/Example?projectId=project-1"]}>
            <FactoryTicketNumberCopy number={number} ticketId="ticket-1" projectId="project-1" />
            <CopyTicketLinkButton ticketId="ticket-1" projectId="project-1" number={number} />
          </MemoryRouter>
        </RoutingProvider>,
      );
      await act(async () =>
        fireEvent.click(screen.getByRole("button", { name: "Copy link to ticket" })),
      );
      const origin = window.location.origin;
      const url = {
        absolute:
          number === null
            ? "https://host.example/embed?host=1#/mount/projects/Example?ticket=ticket-1&projectId=project-1"
            : "https://host.example/embed?host=1#/mount/projects/project-1/T-412",
        relative:
          number === null
            ? `${origin}/embed/mount/projects/Example?host=1&ticket=ticket-1&projectId=project-1`
            : `${origin}/embed/mount/projects/project-1/T-412?host=1`,
      }[kind];
      expect(writeText).toHaveBeenCalledExactlyOnceWith(url);
      if (number === null) return;
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Copy T-412" })));
      const [item] = write.mock.calls[0]![0] as FakeClipboardItem[];
      expect(await item!.items["text/html"]!.text()).toBe(
        `<a href="${url.replaceAll("&", "&amp;")}">T-412</a>`,
      );
    },
  );

  it("copies the project-scoped number as text when rich copying is unavailable", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("ClipboardItem", undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    render(
      <MemoryRouter>
        <FactoryTicketNumberCopy number={412} ticketId="ticket-1" projectId="project-1" />
        <Toaster />
      </MemoryRouter>,
    );
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Copy T-412" })));
    expect(writeText).toHaveBeenCalledExactlyOnceWith("T-412");
    expect(await screen.findByText("T-412 copied")).toBeInTheDocument();
  });

  it("reports a blocked clipboard without inventing a short link", async () => {
    const writeText = vi.fn().mockRejectedValue(new Error("Clipboard API not available"));
    vi.stubGlobal("ClipboardItem", undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    render(
      <MemoryRouter>
        <FactoryTicketNumberCopy number={412} ticketId="ticket-1" projectId="project-1" />
        <Toaster />
      </MemoryRouter>,
    );
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Copy T-412" })));
    expect(await screen.findByText("Couldn’t copy T-412")).toBeInTheDocument();
  });
});
