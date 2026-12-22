// @vitest-environment node
import { describe, expect, it } from "vitest";
import {
  PROJECT_PANEL_SESSION_PARAM,
  PROJECT_TOOL_PARAM,
  sessionPanelSurfaceChanged,
  projectHomePath,
  projectConnectionSearch,
  projectBoardSessionPanelSearch,
  projectNameFromHomePath,
  projectSessionPanelSearch,
  projectToolSearch,
  withLegacyFilesTool,
} from "./projectHomeNavigation";

describe("project home navigation", () => {
  it.each(["", "/ml/omnigent-embed"])("round-trips a project name under mount %j", (mount) => {
    expect(projectHomePath("My Project")).toBe("/projects/My%20Project");
    expect(projectNameFromHomePath(`${mount}${projectHomePath("My Project")}`)).toBe("My Project");
    expect(projectNameFromHomePath(`${mount}${projectHomePath("a/b")}/`)).toBe("a/b");
    expect(projectNameFromHomePath(`${mount}/projects/%E0`)).toBeNull();
    expect(projectNameFromHomePath(`${mount}/projects`)).toBeNull();
    expect(projectNameFromHomePath(`${mount}/projects/a/extra`)).toBeNull();
    expect(projectNameFromHomePath(`${mount}/c/session`)).toBeNull();
  });

  it("links the side panel to a session by an encoded query parameter", () => {
    const search = projectSessionPanelSearch("a b/c&d");
    expect(search).toBe("?session=a+b%2Fc%26d");
    expect(new URLSearchParams(search).get(PROJECT_PANEL_SESSION_PARAM)).toBe("a b/c&d");
  });

  it("opens a team session panel on the board and closes conflicting side surfaces", () => {
    const search = new URLSearchParams(
      "tab=summary&ticket=t1&chat=s1&event=3&tool=team&owner=owner%40example.com",
    );
    expect(projectBoardSessionPanelSearch(search, "agent/1")).toBe(
      "owner=owner%40example.com&session=agent%2F1",
    );
  });

  it.each(["session", "ticket", "chat", "event", "tool", "tab"])(
    "detects a changed %s while a team session resolves",
    (key) => {
      expect(
        sessionPanelSurfaceChanged(
          new URLSearchParams(`${key}=before&folder=notes`),
          new URLSearchParams(`${key}=after&folder=notes`),
        ),
      ).toBe(true);
    },
  );

  it("ignores unrelated and reordered query parameters while a team session resolves", () => {
    expect(
      sessionPanelSurfaceChanged(
        new URLSearchParams("folder=notes&projectId=p1&owner=first"),
        new URLSearchParams("owner=second&projectId=p2&folder=design"),
      ),
    ).toBe(false);
  });

  it("rewrites an old Files view to the Files tool in its place, keeping its folder", () => {
    const rewritten = withLegacyFilesTool(new URLSearchParams("view=files&folder=design%2Fnotes"));
    expect(rewritten?.toString()).toBe("tool=files&folder=design%2Fnotes");
    expect(withLegacyFilesTool(new URLSearchParams("tab=summary&view=files"))?.toString()).toBe(
      "tab=summary&tool=files",
    );
    expect(withLegacyFilesTool(new URLSearchParams("tool=team&view=files"))?.toString()).toBe(
      "tool=files",
    );
  });

  it("leaves a search without the old Files view alone", () => {
    expect(withLegacyFilesTool(new URLSearchParams("tool=files&folder=notes"))).toBeNull();
    expect(withLegacyFilesTool(new URLSearchParams("view=chat"))).toBeNull();
  });

  it("opens a tool, and Files also closes a ticket and its chat", () => {
    const search = new URLSearchParams("tab=summary&ticket=t1&chat=s1&session=lead-1&folder=notes");
    expect(projectToolSearch(search, "team").toString()).toBe(
      "tab=summary&ticket=t1&chat=s1&folder=notes&tool=team",
    );
    const files = projectToolSearch(search, "files");
    expect(files.get(PROJECT_TOOL_PARAM)).toBe("files");
    expect(files.has("ticket")).toBe(false);
    expect(files.has("chat")).toBe(false);
    expect(files.get("folder")).toBe("notes");
  });
});

it("encodes a connection without losing project identity", () => {
  const search = new URLSearchParams("projectId=project-1&tab=summary");
  expect(projectConnectionSearch(search, "jira", "a/b &c").toString()).toBe(
    "projectId=project-1&tab=summary&connections=jira&connection=a%2Fb+%26c",
  );
  expect(search.toString()).toBe("projectId=project-1&tab=summary");
});
