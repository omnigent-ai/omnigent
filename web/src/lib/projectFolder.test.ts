// Guards the default project folder's name and collision suffixes; missed because a
// reviewer reads the slug rule, not the retries a taken folder or a same-slug name needs.
import { describe, expect, it } from "vitest";

import { createProjectFolder, projectFolderSlug } from "./projectFolder";

describe("project folder", () => {
  it("slugs names and skips taken folders", async () => {
    expect(projectFolderSlug("  My Project: v2!  ")).toBe("my-project-v2");
    expect(projectFolderSlug("日本語")).toBe("project");
    expect(projectFolderSlug("a".repeat(70))).toHaveLength(60);
    const taken = new Set(["~/omnigent-projects/my-project", "~/omnigent-projects/my-project-2"]);
    const create = async (path: string) => {
      if (taken.has(path)) throw new Error("directory already exists");
      return path.replace("~", "/home/me");
    };
    await expect(createProjectFolder("My project", create)).resolves.toBe(
      "/home/me/omnigent-projects/my-project-3",
    );
    await expect(
      createProjectFolder("x", async () => {
        throw new Error("host is offline");
      }),
    ).rejects.toThrow("host is offline");
  });
});
