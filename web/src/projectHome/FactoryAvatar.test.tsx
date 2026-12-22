import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { userColor } from "@/lib/userBadge";
import { LEAD_IDENTITY_ID } from "@/lib/factoryApi";
import { TicketLabelChips } from "./FactoryTicketLabelControls";
import { FactoryAvatar } from "./FactoryAvatar";

afterEach(() => {
  cleanup();
  document.documentElement.classList.remove("dark");
});

// The shared Avatar's `sm` rules outrank size classes, so the avatar must never carry it.
describe("FactoryAvatar", () => {
  it.each([
    ["the 20px default", undefined, "size-5"],
    ["a smaller requested size", "size-4", "size-4"],
    ["a larger requested size", "size-20", "size-20"],
  ])("draws %s", (_case, className, size) => {
    render(<FactoryAvatar name="Lee Park" className={className} />);
    const avatar = screen.getByTestId("factory-avatar");
    expect(avatar).not.toHaveAttribute("data-size", "sm");
    expect(avatar).toHaveClass(size);
    expect([...avatar.classList].filter((name) => /^size-/.test(name))).toEqual([size]);
    expect(avatar).toHaveTextContent("LP");
  });
});

it.each(["light", "dark"])("keeps a role's color across surfaces and mounts in %s mode", (mode) => {
  document.documentElement.classList.toggle("dark", mode === "dark");
  const roleId = "role-engineer";
  function Surfaces({ name }: { name: string }) {
    const labels = [{ key: "assignee", value: name, identity_id: roleId }];
    return (
      <>
        <FactoryAvatar name={name} roleId={roleId} colorKey="lee@example.test" />
        <TicketLabelChips labels={labels} ask={null} viewerId={null} />
        <TicketLabelChips labels={labels} ask={null} viewerId={null} compact />
      </>
    );
  }
  function backgrounds() {
    return screen.getAllByTestId("factory-avatar").map((avatar) => {
      const fallback = avatar.querySelector<HTMLElement>("[data-slot=avatar-fallback]")!;
      expect(fallback).toHaveClass("text-foreground");
      return fallback.style.backgroundColor;
    });
  }
  const view = render(<Surfaces name="Engineer" />);
  const colors = backgrounds();
  expect(colors).toHaveLength(3);
  expect(colors[0]).toMatch(
    /^color-mix\(in oklab, var\(--(chart-[123]|status-purple)\) 30%, var\(--background\)\)$/,
  );
  expect(new Set(colors).size).toBe(1);
  view.rerender(<Surfaces name="Renamed engineer" />);
  expect(backgrounds()).toEqual(colors);
  view.unmount();
  render(<Surfaces name="Engineer" />);
  expect(backgrounds()).toEqual(colors);
});

it("uses the role-only purple token in the avatar tint", () => {
  // FNV-1a of role-2 is 1543535530: slot 2 in the four-color role palette.
  const roleId = "role-2";
  expect(userColor(roleId)).toBe("var(--chart-1)");
  render(<FactoryAvatar name="Engineer" roleId={roleId} />);
  expect(screen.getByText("E").style.backgroundColor).toBe(
    "color-mix(in oklab, var(--status-purple) 30%, var(--background))",
  );
});

it("keeps the Lead's existing color for both forms of its id", () => {
  render(
    <>
      <FactoryAvatar name="Lead" roleId={LEAD_IDENTITY_ID} />
      <FactoryAvatar name="Lead" roleId="00000000000000000000000000000001" />
      <TicketLabelChips
        labels={[
          { key: "assignee", value: "Lead", identity_id: "00000000000000000000000000000001" },
        ]}
        ask={null}
        viewerId={null}
        compact
      />
    </>,
  );
  for (const avatar of screen.getAllByTestId("factory-avatar")) {
    const fallback = avatar.querySelector<HTMLElement>("[data-slot=avatar-fallback]")!;
    expect(fallback.style.backgroundColor).toBe(userColor(LEAD_IDENTITY_ID));
    expect(fallback).toHaveClass("text-white");
  }
});

it("preserves person colors", () => {
  render(<FactoryAvatar name="Lee Park" colorKey="lee@example.test" />);
  const fallback = screen.getByText("LP");
  expect(fallback.style.backgroundColor).toBe(userColor("lee@example.test"));
  expect(fallback).toHaveClass("text-white");
});
