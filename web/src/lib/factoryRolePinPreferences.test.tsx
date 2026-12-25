// Guards persisted role pins, viewer/project isolation and live sharing between mounted readers.
import { cleanup, render, screen, within } from "@testing-library/react";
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
  return ["one", "two"].flatMap((projectId) =>
    [
      { id: "orchestrator", is_lead: true },
      { id: "reviewer", is_lead: false },
    ].map((role) => (
      <button
        type="button"
        key={`${projectId}:${role.id}`}
        aria-pressed={isPinned(projectId, role)}
        onClick={() => togglePin(projectId, role)}
      >
        {projectId} {role.id}
      </button>
    )),
  );
}

it("shares pins live, isolates viewers and projects, and preserves them while disabled and remounted", async () => {
  const readers = (enabled = true, viewer = "viewer") => (
    <>
      <section aria-label="Team">
        <Pins enabled={enabled} viewer={viewer} />
      </section>
      <section aria-label="Sidebar">
        <Pins enabled={enabled} viewer={viewer} />
      </section>
    </>
  );
  const view = render(readers());
  const pin = (reader: string, name = "one orchestrator") =>
    within(screen.getByRole("region", { name: reader })).getByRole("button", { name });
  expect(pin("Team")).toHaveAttribute("aria-pressed", "true");
  expect(pin("Team", "one reviewer")).toHaveAttribute("aria-pressed", "false");
  expect(localStorage.length).toBe(0);
  await userEvent.click(pin("Team"));
  expect(pin("Team")).toHaveAttribute("aria-pressed", "false");
  expect(pin("Sidebar")).toHaveAttribute("aria-pressed", "false");
  expect(pin("Sidebar", "two orchestrator")).toHaveAttribute("aria-pressed", "true");
  await userEvent.click(pin("Sidebar", "one reviewer"));
  expect(pin("Team", "one reviewer")).toHaveAttribute("aria-pressed", "true");
  expect(pin("Sidebar", "one reviewer")).toHaveAttribute("aria-pressed", "true");
  expect(pin("Team", "two reviewer")).toHaveAttribute("aria-pressed", "false");
  view.rerender(readers(true, "other"));
  expect(pin("Team")).toHaveAttribute("aria-pressed", "true");
  expect(pin("Team", "one reviewer")).toHaveAttribute("aria-pressed", "false");
  view.rerender(readers());
  expect(pin("Team")).toHaveAttribute("aria-pressed", "false");
  const read = vi.spyOn(Storage.prototype, "getItem");
  const write = vi.spyOn(Storage.prototype, "setItem");
  view.rerender(readers(false));
  expect(pin("Team")).toHaveAttribute("aria-pressed", "true");
  expect(pin("Team", "one reviewer")).toHaveAttribute("aria-pressed", "false");
  await userEvent.click(pin("Team"));
  await userEvent.click(pin("Team", "one reviewer"));
  expect(pin("Sidebar")).toHaveAttribute("aria-pressed", "true");
  expect(pin("Sidebar", "one reviewer")).toHaveAttribute("aria-pressed", "false");
  expect(read).not.toHaveBeenCalled();
  expect(write).not.toHaveBeenCalled();
  view.rerender(readers());
  expect(pin("Team")).toHaveAttribute("aria-pressed", "false");
  expect(pin("Team", "one reviewer")).toHaveAttribute("aria-pressed", "true");
  view.unmount();
  render(readers());
  expect(pin("Sidebar")).toHaveAttribute("aria-pressed", "false");
  expect(pin("Sidebar", "one reviewer")).toHaveAttribute("aria-pressed", "true");
});

it("uses role defaults for corrupt JSON and malformed storage shapes", () => {
  for (const stored of ["invalid", "null", "[]", '{"orchestrator":"false"}']) {
    localStorage.setItem('omnigent:factory-role-pins:["viewer","one"]', stored);
    const view = render(<Pins />);
    expect(screen.getByRole("button", { name: "one orchestrator" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByRole("button", { name: "one reviewer" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    view.unmount();
  }
});
