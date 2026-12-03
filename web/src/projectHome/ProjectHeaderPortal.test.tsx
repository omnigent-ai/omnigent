import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import {
  ProjectHeaderHost,
  ProjectHeaderPortal,
  ProjectViewTabsHost,
  ProjectViewTabsPortal,
} from "./ProjectHeaderPortal";

afterEach(cleanup);

it.each([true, false])(
  "places the project header in its main column when enabled=%s",
  (enabled) => {
    render(
      <div>
        <ProjectHeaderPortal enabled={enabled}>
          <header aria-label="Project title bar">Project actions</header>
        </ProjectHeaderPortal>
        <main>
          <ProjectHeaderHost />
          Board
        </main>
        <aside aria-label="Project tools">Files</aside>
      </div>,
    );
    const main = screen.getByRole("main");
    const header = screen.getByRole("banner", { name: "Project title bar" });
    expect(main.contains(header)).toBe(enabled);
    expect(within(main).queryByRole("complementary")).toBeNull();
    expect(screen.getByRole("complementary", { name: "Project tools" }).parentElement).toBe(
      main.parentElement,
    );
  },
);

it("places the main view switch beside the project name", () => {
  render(
    <>
      <header>
        <h1>Example project</h1>
        <ProjectViewTabsHost />
      </header>
      <main>
        <ProjectViewTabsPortal>
          <div role="tablist" aria-label="Project views">
            Board / Summary
          </div>
        </ProjectViewTabsPortal>
      </main>
    </>,
  );
  expect(screen.getByRole("banner")).toContainElement(
    screen.getByRole("tablist", { name: "Project views" }),
  );
  expect(screen.getByRole("main")).not.toContainElement(screen.getByRole("tablist"));
});
