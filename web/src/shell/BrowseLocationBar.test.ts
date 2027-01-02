import { describe, expect, it } from "vitest";
import type { WorkspaceReach } from "@/hooks/useWorkspaceChangedFiles";
import {
  AT_TOP_FOLDER_REASON,
  browseNavigation,
  HOSTLESS_REASON,
  SANDBOXED_REASON,
  WORKSPACE_ONLY_REASON,
} from "./BrowseLocationBar";
import { OUTSIDE_REACH_REASON } from "./fileTree/treeRoot";

const workspace = "/home/user/project";
const roamingReach: WorkspaceReach = { unconfined: true, roots: [] };

describe("browseNavigation", () => {
  it("steps up inside the workspace and offers the way back", () => {
    expect(
      browseNavigation({
        current: "/home/user/project/src/lib",
        workspace,
        hostId: null,
        canBrowseOutside: false,
        reach: null,
      }),
    ).toEqual({
      canRoam: false,
      parent: "/home/user/project/src",
      parentUnavailableReason: null,
      workspaceRoot: workspace,
    });
  });

  it("stops at the workspace root for a viewer who can't roam", () => {
    expect(
      browseNavigation({
        current: workspace,
        workspace,
        hostId: "host_1",
        canBrowseOutside: false,
        reach: roamingReach,
      }),
    ).toEqual({
      canRoam: false,
      parent: null,
      parentUnavailableReason: OUTSIDE_REACH_REASON,
      workspaceRoot: null,
    });
  });

  it("steps above the workspace for an owner on a host that reaches outside it", () => {
    expect(
      browseNavigation({
        current: workspace,
        workspace,
        hostId: "host_1",
        canBrowseOutside: true,
        reach: roamingReach,
      }),
    ).toEqual({
      canRoam: true,
      parent: "/home/user",
      parentUnavailableReason: null,
      workspaceRoot: null,
    });
  });

  it("knows the workspace root however its path is spelled", () => {
    const at = (current: string, root: string) =>
      browseNavigation({
        current,
        workspace: root,
        hostId: null,
        canBrowseOutside: false,
        reach: null,
      }).workspaceRoot;
    expect(at("/home/user/project/", workspace)).toBeNull();
    expect(at("C:\\work\\project", "C:/work/project")).toBeNull();
    expect(at("/home/user/project/src", workspace)).toBe(workspace);
  });

  it("offers only the way back to a viewer who can't roam, from a folder outside the workspace", () => {
    expect(
      browseNavigation({
        current: "/home/user/elsewhere",
        workspace,
        hostId: "host_1",
        canBrowseOutside: false,
        reach: roamingReach,
      }),
    ).toEqual({
      canRoam: false,
      parent: null,
      parentUnavailableReason: OUTSIDE_REACH_REASON,
      workspaceRoot: workspace,
    });
  });

  it("doesn't roam for an owner before the session says what it can reach", () => {
    expect(
      browseNavigation({
        current: workspace,
        workspace,
        hostId: "host_1",
        canBrowseOutside: true,
        reach: null,
      }),
    ).toEqual({
      canRoam: false,
      parent: null,
      parentUnavailableReason: WORKSPACE_ONLY_REASON,
      workspaceRoot: null,
    });
  });

  it("doesn't roam without a host to browse", () => {
    expect(
      browseNavigation({
        current: workspace,
        workspace,
        hostId: null,
        canBrowseOutside: true,
        reach: roamingReach,
      }),
    ).toMatchObject({ canRoam: false, parent: null, parentUnavailableReason: HOSTLESS_REASON });
  });

  it("says a sandbox keeps an owner's session inside its workspace", () => {
    expect(
      browseNavigation({
        current: workspace,
        workspace,
        hostId: "host_1",
        canBrowseOutside: true,
        reach: { unconfined: false, roots: [] },
      }),
    ).toMatchObject({ parent: null, parentUnavailableReason: SANDBOXED_REASON });
  });

  it("says there is nothing above the filesystem root", () => {
    expect(
      browseNavigation({
        current: "/",
        workspace,
        hostId: "host_1",
        canBrowseOutside: true,
        reach: roamingReach,
      }),
    ).toMatchObject({ parent: null, parentUnavailableReason: AT_TOP_FOLDER_REASON });
  });
});
