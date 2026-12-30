import { describe, expect, it, vi } from "vitest";

import { sidebarNavCommands } from "./sidebarNavCommands";

describe("sidebarNavCommands", () => {
  it("offers each destination only while its nav link is shown", () => {
    const navigate = vi.fn();
    const all = sidebarNavCommands(
      {
        canvas: { enabled: true, to: "/canvas?c=main" },
        usage: { enabled: true, to: "/usage" },
        failures: { enabled: true, to: "/failures" },
      },
      navigate,
    );
    expect(all.map((command) => command.label)).toEqual([
      "Go to Failures",
      "Go to Canvas",
      "Go to Usage",
    ]);
    all.forEach((command) => command.run());
    expect(navigate.mock.calls).toEqual([["/failures"], ["/canvas?c=main"], ["/usage"]]);

    expect(
      sidebarNavCommands(
        {
          canvas: { enabled: false, to: "/canvas" },
          usage: { enabled: false, to: "/usage" },
          failures: { enabled: false, to: "/failures" },
        },
        navigate,
      ),
    ).toEqual([]);
  });
});
