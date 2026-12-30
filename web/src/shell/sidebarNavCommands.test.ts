import { describe, expect, it, vi } from "vitest";

import { sidebarNavCommands } from "./sidebarNavCommands";

describe("sidebarNavCommands", () => {
  it("offers each destination only while its nav link is shown", () => {
    const navigate = vi.fn();
    const all = sidebarNavCommands(
      {
        overview: { enabled: true, to: "/overview" },
        canvas: { enabled: true, to: "/canvas?c=main" },
        usage: { enabled: true, to: "/usage" },
      },
      navigate,
    );
    expect(all.map((command) => command.label)).toEqual([
      "Go to Overview",
      "Go to Canvas",
      "Go to Usage",
    ]);
    all.forEach((command) => command.run());
    expect(navigate.mock.calls).toEqual([["/overview"], ["/canvas?c=main"], ["/usage"]]);

    expect(
      sidebarNavCommands(
        {
          overview: { enabled: false, to: "/overview" },
          canvas: { enabled: false, to: "/canvas" },
          usage: { enabled: false, to: "/usage" },
        },
        navigate,
      ),
    ).toEqual([]);
  });
});
