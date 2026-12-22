import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { DisabledActionTooltip } from "./DisabledActionTooltip";

afterEach(cleanup);

it("moves focus to the enabled button when its restriction clears", async () => {
  const user = userEvent.setup();
  const onClick = vi.fn();
  const { rerender } = render(
    <DisabledActionTooltip reason="Checking session capabilities…" label="Fork">
      <button type="button" disabled onClick={onClick}>
        Fork
      </button>
    </DisabledActionTooltip>,
  );
  await user.tab();
  expect(screen.getByRole("group", { name: "Fork" })).toHaveFocus();
  await waitFor(() =>
    expect(screen.getByRole("tooltip")).toHaveTextContent("Checking session capabilities…"),
  );

  rerender(
    <DisabledActionTooltip label="Fork">
      <button type="button" onClick={onClick}>
        Fork
      </button>
    </DisabledActionTooltip>,
  );
  expect(screen.getByRole("button", { name: "Fork" })).toHaveFocus();
  expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  await user.keyboard("{Enter}");
  expect(onClick).toHaveBeenCalledOnce();
});

it("does not reopen a cleared tooltip when the restriction returns", async () => {
  const user = userEvent.setup();
  const content = (reason?: string) => (
    <>
      <DisabledActionTooltip reason={reason}>
        <button type="button">Fork</button>
      </DisabledActionTooltip>
      <button type="button">Another action</button>
    </>
  );
  const { rerender } = render(content("Checking session capabilities…"));
  await user.tab();
  await waitFor(() => expect(screen.getByRole("tooltip")).toBeVisible());

  rerender(content());
  await user.tab();
  expect(screen.getByRole("button", { name: "Another action" })).toHaveFocus();
  rerender(content("Checking session capabilities…"));
  expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
});

// Interactive guidance keeps the trigger stable and returns focus when ownership resolves.
it("hands focus back from a guidance link when its restriction clears", async () => {
  const user = userEvent.setup();
  const content = (restricted: boolean) => (
    <DisabledActionTooltip
      reason={restricted ? <a href="/connections">Manage in Connections</a> : undefined}
      label="Edit automation"
      interactive={restricted}
      openOnClick={restricted}
    >
      <button type="button" disabled={restricted}>
        Edit automation
      </button>
    </DisabledActionTooltip>
  );
  const { rerender } = render(content(true));
  const trigger = screen.getByRole("group", { name: "Edit automation" });
  await user.tab();
  expect(trigger).toHaveFocus();
  await user.tab();
  expect(screen.getByRole("link", { name: "Manage in Connections" })).toHaveFocus();
  await user.keyboard("{Escape}");
  expect(trigger).toHaveFocus();
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  await user.keyboard("{Enter}{Tab}");
  expect(screen.getByRole("link", { name: "Manage in Connections" })).toHaveFocus();
  rerender(content(false));
  expect(screen.getByRole("button", { name: "Edit automation" })).toHaveFocus();
  expect(screen.getByRole("button", { name: "Edit automation" }).parentElement).toBe(trigger);
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
});
