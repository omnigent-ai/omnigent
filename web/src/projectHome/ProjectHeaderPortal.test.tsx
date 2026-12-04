import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { ProjectHeaderHost, ProjectHeaderPortal } from "./ProjectHeaderPortal";
import { ProjectHomeTabs } from "./ProjectSummary";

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

it.each(["home", "board", "summary", "rules"] as const)(
  "keeps the %s view switch in the toolbar below the project title",
  (view) => {
    render(
      <>
        <ProjectHeaderPortal enabled>
          <header>
            <h1>Example project</h1>
          </header>
        </ProjectHeaderPortal>
        <main>
          <ProjectHeaderHost />
          <ProjectHomeTabs
            view={view}
            onChange={() => {}}
            showHome
            end={<button type="button">View options</button>}
          />
        </main>
      </>,
    );
    const tabs = screen.getByRole("tablist", { name: "Project views" });
    const toolbar = tabs.parentElement!;
    const header = screen.getByRole("banner");
    expect(screen.getByRole("main")).toContainElement(toolbar);
    expect(header).not.toContainElement(tabs);
    expect(header.compareDocumentPosition(toolbar) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(toolbar).getByRole("button", { name: "View options" })).toBeVisible();
    expect(within(tabs).getByRole("tab", { selected: true }).textContent?.toLowerCase()).toBe(view);
  },
);
