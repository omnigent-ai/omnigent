import genieCodeLogo from "@/assets/genie-code-logo.svg";
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { ComposerAgentIcon } from "./ComposerAgentIcon";
import { ComposerAgentIcon as NewChatAgentIcon } from "@/shell/NewChatDialog";

afterEach(cleanup);

describe.each([
  ["session composer", ComposerAgentIcon],
  ["new-session composer", NewChatAgentIcon],
] as const)("%s Genie icon", (_surface, Icon) => {
  it("shows the fixed-color mark for the built-in Genie", () => {
    const { container } = render(<Icon agent={{ name: "genie", harness: "genie" }} />);
    const mark = container.querySelector("img");
    expect(mark).toHaveAttribute("src", genieCodeLogo);
    expect(mark).not.toHaveClass("dark:invert");
  });

  it("keeps a custom agent on the Genie harness mono, like custom Claude or Codex agents", () => {
    const { container } = render(<Icon agent={{ name: "custom-reviewer", harness: "genie" }} />);
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("svg")).toBeTruthy();
  });
});
