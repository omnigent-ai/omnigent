// A watcher's buttons hold each other while any of its writes runs.
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { WatcherActions, type WatcherWrites } from "./WatcherActions";

afterEach(cleanup);

function write(isPending: boolean) {
  return { isPending, isError: false, error: null, mutate: () => undefined };
}

describe("WatcherActions", () => {
  // Guards the cross-disable: a second write started while one runs could race it.
  it.each(["desiredState", "repair", "remove"] as const)(
    "holds every button while its %s write runs",
    (running) => {
      const writes: WatcherWrites = {
        desiredState: write(running === "desiredState"),
        repair: write(running === "repair"),
        remove: write(running === "remove"),
      };
      render(
        <WatcherActions
          id="connection-1"
          label="example/widgets"
          desiredState="active"
          action="repair_watcher"
          writes={writes}
        />,
      );
      const buttons = screen.getAllByRole("button");
      expect(buttons).toHaveLength(3);
      for (const button of buttons) expect(button).toBeDisabled();
    },
  );
});
