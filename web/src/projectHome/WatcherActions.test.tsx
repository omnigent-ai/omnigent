// A watcher's buttons call their own action and hold each other while any write runs.
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { WatcherActions, type WatcherPending } from "./WatcherActions";

afterEach(cleanup);

const idle: WatcherPending = { desiredState: false, repair: false, remove: false };

function renderActions(pending: WatcherPending, removeLabel?: string) {
  const callbacks = { onPause: vi.fn(), onResume: vi.fn(), onRepair: vi.fn(), onRemove: vi.fn() };
  render(
    <WatcherActions
      label="example/widgets"
      desiredState="active"
      action="repair_watcher"
      pending={pending}
      removeLabel={removeLabel}
      {...callbacks}
    />,
  );
  return callbacks;
}

describe("WatcherActions", () => {
  // A rule names its remove button Delete; the Slack tests only see Disconnect.
  it("names the remove button for its caller and runs each action once", () => {
    const callbacks = renderActions(idle, "Delete");
    fireEvent.click(screen.getByRole("button", { name: "Pause example/widgets" }));
    fireEvent.click(screen.getByRole("button", { name: "Repair example/widgets" }));
    fireEvent.click(screen.getByRole("button", { name: "Delete example/widgets" }));
    expect(callbacks.onPause).toHaveBeenCalledOnce();
    expect(callbacks.onRepair).toHaveBeenCalledOnce();
    expect(callbacks.onRemove).toHaveBeenCalledOnce();
    expect(callbacks.onResume).not.toHaveBeenCalled();
  });

  // Guards the cross-disable: a second write started while one runs could race it.
  it.each(["desiredState", "repair", "remove"] as const)(
    "holds every button while its %s write runs",
    (write) => {
      renderActions({ ...idle, [write]: true });
      const buttons = screen.getAllByRole("button");
      expect(buttons).toHaveLength(3);
      for (const button of buttons) expect(button).toBeDisabled();
    },
  );
});
