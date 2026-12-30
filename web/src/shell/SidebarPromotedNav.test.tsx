// Focus after the Edit sidebar dialog, under React 18's ref rules.
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { InboxIcon, MessageCirclePlusIcon } from "lucide-react";
import type { ComponentProps } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import type * as ContextMenuModule from "@/components/ui/context-menu";
import { Link } from "@/lib/routing";

import { PromotedNavCustomization, PromotedNavItemMenu } from "./SidebarPromotedNav";

// React 18 drops a `ref` given to a function component that doesn't forward it, as the
// shipped ContextMenuTrigger is; tests run React 19, which would pass it on.
vi.mock("@/components/ui/context-menu", async (importOriginal) => {
  const actual = await importOriginal<typeof ContextMenuModule>();
  function ContextMenuTrigger(props: ComponentProps<typeof actual.ContextMenuTrigger>) {
    const { ref: _dropped, ...rest } = props as typeof props & { ref?: unknown };
    return <actual.ContextMenuTrigger {...rest} />;
  }
  return { ...actual, ContextMenuTrigger };
});

afterEach(() => localStorage.clear());

const ITEMS = [
  { id: "new-session", label: "New session", icon: MessageCirclePlusIcon, to: "/" },
  { id: "inbox", label: "Inbox", icon: InboxIcon, to: "/inbox" },
];

function Rows({ items = ITEMS }: { items?: typeof ITEMS }) {
  return (
    <MemoryRouter>
      <PromotedNavCustomization items={ITEMS} hidden={new Set()}>
        {items.map(({ id, label, to }) => (
          <PromotedNavItemMenu key={id} id={id} to={to}>
            <Link to={to} componentId={`test.${id}`}>
              {label}
            </Link>
          </PromotedNavItemMenu>
        ))}
      </PromotedNavCustomization>
    </MemoryRouter>
  );
}

function openEditSidebarFrom(row: HTMLElement) {
  fireEvent.contextMenu(row);
  fireEvent.click(screen.getByRole("menuitem", { name: "Edit sidebar…" }));
  return screen.getByRole("dialog", { name: "Edit sidebar" });
}

describe("Edit sidebar focus", () => {
  it("returns focus to the row the menu opened from, with nothing hidden", async () => {
    render(<Rows />);
    const inbox = screen.getByRole("link", { name: "Inbox" });

    fireEvent.keyDown(openEditSidebarFrom(inbox), { key: "Escape" });
    await waitFor(() => expect(inbox).toHaveFocus());
  });

  it("records the row from the keyboard's menu keys too", async () => {
    render(<Rows />);
    const inbox = screen.getByRole("link", { name: "Inbox" });

    fireEvent.keyDown(inbox, { key: "F10", shiftKey: true });
    fireEvent.click(screen.getByRole("menuitem", { name: "Edit sidebar…" }));
    fireEvent.keyDown(screen.getByRole("dialog", { name: "Edit sidebar" }), { key: "Escape" });
    await waitFor(() => expect(inbox).toHaveFocus());
  });

  it("falls back to the first row on the page once the source row is gone", async () => {
    const { rerender } = render(<Rows />);
    const dialog = openEditSidebarFrom(screen.getByRole("link", { name: "Inbox" }));
    expect(within(dialog).getAllByRole("switch")).toHaveLength(2);

    rerender(<Rows items={ITEMS.slice(0, 1)} />);
    fireEvent.keyDown(screen.getByRole("dialog", { name: "Edit sidebar" }), { key: "Escape" });
    await waitFor(() => expect(screen.getByRole("link", { name: "New session" })).toHaveFocus());
  });
});
