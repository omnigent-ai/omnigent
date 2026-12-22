import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { useFactoryRolePins } from "./factoryRolePinPreferences";

afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.restoreAllMocks();
});

function Pins({ viewer = "viewer", enabled = true }: { viewer?: string; enabled?: boolean }) {
  const { isPinned, togglePin } = useFactoryRolePins(["one", "two"], viewer, enabled);
  return ["one", "two"].map((projectId) => (
    <button
      type="button"
      key={projectId}
      aria-pressed={isPinned(projectId, { id: "orchestrator", is_lead: true })}
      onClick={() => togglePin(projectId, { id: "orchestrator", is_lead: true })}
    >
      {projectId}
    </button>
  ));
}

it("keeps Lead defaults without storage and separates viewers and projects", async () => {
  const view = render(<Pins />);
  expect(screen.getByRole("button", { name: "one" })).toHaveAttribute("aria-pressed", "true");
  expect(localStorage.length).toBe(0);
  await userEvent.click(screen.getByRole("button", { name: "one" }));
  expect(screen.getByRole("button", { name: "one" })).toHaveAttribute("aria-pressed", "false");
  expect(screen.getByRole("button", { name: "two" })).toHaveAttribute("aria-pressed", "true");
  view.rerender(<Pins viewer="other" />);
  expect(screen.getByRole("button", { name: "one" })).toHaveAttribute("aria-pressed", "true");
  view.rerender(<Pins />);
  expect(screen.getByRole("button", { name: "one" })).toHaveAttribute("aria-pressed", "false");
  view.unmount();
  render(<Pins />);
  expect(screen.getByRole("button", { name: "one" })).toHaveAttribute("aria-pressed", "false");
});

it.each(["invalid", "null", "[]", '{"orchestrator":"false"}'])(
  "uses the Lead default for malformed storage %s",
  (stored) => {
    localStorage.setItem('omnigent:factory-role-pins:["viewer","one"]', stored);
    render(<Pins />);
    expect(screen.getByRole("button", { name: "one" })).toHaveAttribute("aria-pressed", "true");
  },
);

it("does not read or write pin storage while Factory is off", async () => {
  const read = vi.spyOn(Storage.prototype, "getItem");
  const write = vi.spyOn(Storage.prototype, "setItem");
  render(<Pins enabled={false} />);
  await userEvent.click(screen.getByRole("button", { name: "one" }));
  expect(read).not.toHaveBeenCalled();
  expect(write).not.toHaveBeenCalled();
});
