import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type * as HostModule from "@/lib/host";
import type * as IdentityModule from "@/lib/identity";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => "user-1",
}));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  getOmnigentServerIdentity: () => "https://server.example.com",
}));

import {
  MAX_PINNED_SESSION_LINKS,
  pinSessionLink,
  resetPinnedSessionLinksForTests,
} from "@/lib/pinnedSessionLinks";
import { ComposerSessionLinksMenu } from "./ComposerSessionLinks";

afterEach(() => {
  cleanup();
  resetPinnedSessionLinksForTests();
  window.localStorage.clear();
});

const menu = () => screen.getByRole("dialog", { name: "Session links" });

async function openMenu(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: "Session links" }));
}

describe("ComposerSessionLinksMenu", () => {
  it("starts empty and pins then unpins a typed address from its row", async () => {
    const user = userEvent.setup();
    render(<ComposerSessionLinksMenu conversationId="conv-1" />);
    await openMenu(user);
    expect(within(menu()).getByText(/Nothing pinned yet/)).toBeVisible();
    await user.type(within(menu()).getByLabelText("Link to pin"), "localhost:3000");
    await user.click(within(menu()).getByRole("button", { name: "Pin" }));
    const row = within(menu()).getByTestId("session-links-pinned-row");
    expect(within(row).getByRole("link")).toHaveAttribute("href", "http://localhost:3000/");
    expect(within(row).getByRole("link")).toHaveAttribute("target", "_blank");
    await user.click(within(row).getByRole("button", { name: "Unpin localhost:3000" }));
    expect(within(menu()).getByText(/Nothing pinned yet/)).toBeVisible();
  });

  it("shows only pins belonging to this session and updates when another control pins", async () => {
    const user = userEvent.setup();
    render(<ComposerSessionLinksMenu conversationId="conv-1" />);
    act(() => {
      pinSessionLink("conv-1", { kind: "url", target: "https://example.com/", label: "docs" });
      pinSessionLink("conv-2", {
        kind: "url",
        target: "https://example.com/other",
        label: "other",
      });
    });
    await openMenu(user);
    expect(within(menu()).getAllByRole("link")).toHaveLength(1);
    expect(within(menu()).getByRole("link", { name: /docs/ })).toHaveAttribute(
      "href",
      "https://example.com/",
    );
  });

  it("rejects invalid addresses and reports the pin cap without dropping earlier pins", async () => {
    const user = userEvent.setup();
    render(<ComposerSessionLinksMenu conversationId="conv-1" />);
    await openMenu(user);
    const input = within(menu()).getByLabelText("Link to pin");
    await user.type(input, "https://user:secret@example.com");
    await user.click(within(menu()).getByRole("button", { name: "Pin" }));
    expect(within(menu()).getByRole("status")).toHaveTextContent("Enter a web address");
    act(() => {
      for (let i = 0; i < MAX_PINNED_SESSION_LINKS; i++) {
        pinSessionLink("conv-1", {
          kind: "url",
          target: `https://example.com/${i}`,
          label: `link ${i}`,
        });
      }
    });
    await user.clear(input);
    await user.type(input, "https://example.com/extra");
    await user.click(within(menu()).getByRole("button", { name: "Pin" }));
    expect(within(menu()).getByRole("status")).toHaveTextContent("Unpin a link to pin another");
    expect(within(menu()).getAllByRole("link")).toHaveLength(MAX_PINNED_SESSION_LINKS);
  });
});
