import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SERVER_INFO_OFFLINE_FALLBACK } from "./bootCapabilities";
import { isFeatureEnabled } from "./capabilities";
import { getOmnigentServerIdentity } from "./host";
import {
  activeUiFeatureOverrides,
  canBootstrapQuickPick,
  canOverrideUiFeatures,
  clearUiFeatureOverrides,
  readUiFeatureOverrides,
  resetUiFeatureOverridesForTests,
  writeUiFeatureOverride,
} from "./uiFeatureOverrides";

vi.mock("./host", () => ({ getOmnigentServerIdentity: vi.fn(), hostFetch: vi.fn() }));

const key = 'omnigent:ui-feature-overrides:v1:"server-a"';
const info = (features: Record<string, boolean>) => ({ ...SERVER_INFO_OFFLINE_FALLBACK, features });

beforeEach(() => {
  localStorage.clear();
  resetUiFeatureOverridesForTests();
  vi.mocked(getOmnigentServerIdentity).mockReturnValue("server-a");
});

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
  resetUiFeatureOverridesForTests();
});

describe("UI feature overrides", () => {
  it("scopes, writes, and removes decisions for each server", () => {
    expect(writeUiFeatureOverride("canvas", true)).toBe(true);
    expect(localStorage.getItem(key)).toBe('{"canvas":true}');
    vi.mocked(getOmnigentServerIdentity).mockReturnValue("server-b");
    expect(readUiFeatureOverrides()).toEqual({});
    expect(writeUiFeatureOverride("canvas", false)).toBe(true);
    expect(localStorage.getItem('omnigent:ui-feature-overrides:v1:"server-b"')).toBe(
      '{"canvas":false}',
    );
    vi.mocked(getOmnigentServerIdentity).mockReturnValue("server-a");
    expect(readUiFeatureOverrides()).toEqual({ canvas: true });
    expect(writeUiFeatureOverride("session_overview", false)).toBe(true);
    expect(writeUiFeatureOverride("canvas", null)).toBe(true);
    expect(readUiFeatureOverrides()).toEqual({ session_overview: false });
    expect(writeUiFeatureOverride("session_overview", null)).toBe(true);
    expect(localStorage.getItem(key)).toBeNull();
  });

  it("clears this server's entire entry and cached choices", () => {
    const otherKey = 'omnigent:ui-feature-overrides:v1:"server-b"';
    localStorage.setItem(
      key,
      JSON.stringify({ quick_pick_palette: true, canvas: false, unknown: true }),
    );
    localStorage.setItem(otherKey, '{"canvas":true}');
    expect(readUiFeatureOverrides()).toEqual({ quick_pick_palette: true, canvas: false });
    expect(clearUiFeatureOverrides()).toBe(true);
    expect(localStorage.getItem(key)).toBeNull();
    expect(localStorage.getItem(otherKey)).toBe('{"canvas":true}');
    expect(readUiFeatureOverrides()).toEqual({});
    localStorage.setItem(key, '{"canvas":true}');
    expect(readUiFeatureOverrides()).toEqual({});
  });

  it.each(["{", "null", "[]", '"true"'])("ignores malformed or non-object storage %s", (raw) => {
    localStorage.setItem(key, raw);
    expect(readUiFeatureOverrides()).toEqual({});
  });

  it("ignores unknown names and non-booleans and caches the read", () => {
    localStorage.setItem(
      key,
      JSON.stringify({ canvas: false, session_overview: "true", usage_page: true, unknown: true }),
    );
    expect(readUiFeatureOverrides()).toEqual({ canvas: false });
    localStorage.setItem(key, '{"canvas":true}');
    expect(readUiFeatureOverrides()).toEqual({ canvas: false });
  });

  it.each([
    { choice: false, expected: { canvas: false, session_overview: false } },
    { choice: null, expected: { session_overview: false } },
  ])("preserves another tab's changes when saving $choice", ({ choice, expected }) => {
    localStorage.setItem(key, '{"canvas":true}');
    expect(readUiFeatureOverrides()).toEqual({ canvas: true });
    localStorage.setItem(
      key,
      JSON.stringify({
        canvas: true,
        session_overview: false,
        usage_page: true,
        sidebar_grouping_ui: "invalid",
      }),
    );
    expect(readUiFeatureOverrides()).toEqual({ canvas: true });
    expect(writeUiFeatureOverride("canvas", choice)).toBe(true);
    expect(JSON.parse(localStorage.getItem(key)!)).toEqual(expected);
  });

  it("does not overwrite saved choices when a fresh read fails", () => {
    localStorage.setItem(key, '{"canvas":true,"session_overview":false}');
    expect(readUiFeatureOverrides()).toEqual({ canvas: true, session_overview: false });
    const read = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("denied");
    });
    expect(writeUiFeatureOverride("canvas", null)).toBe(false);
    read.mockRestore();
    expect(localStorage.getItem(key)).toBe('{"canvas":true,"session_overview":false}');
  });

  it("ignores overrides for removed sidebar flags", () => {
    localStorage.setItem(
      key,
      JSON.stringify({ sidebar_saved_views: true, sidebar_windowed_rows: false }),
    );
    expect(readUiFeatureOverrides()).toEqual({});
    const reported = info({
      quick_pick_palette: true,
      sidebar_saved_views: false,
      sidebar_windowed_rows: true,
    });
    expect(isFeatureEnabled(reported, "sidebar_saved_views")).toBe(false);
    expect(isFeatureEnabled(reported, "sidebar_windowed_rows")).toBe(true);
    expect(activeUiFeatureOverrides(reported)).toEqual([]);
    expect(writeUiFeatureOverride("sidebar_saved_views", true)).toBe(false);
    expect(writeUiFeatureOverride("sidebar_windowed_rows", false)).toBe(false);
  });

  it("overrides Workspace sidebar v2 and Pull Requests v2", () => {
    const reported = info({
      quick_pick_palette: true,
      workspace_sidebar_v2: false,
      pull_requests_v2: false,
    });
    expect(writeUiFeatureOverride("workspace_sidebar_v2", true)).toBe(true);
    expect(writeUiFeatureOverride("pull_requests_v2", true)).toBe(true);
    expect(isFeatureEnabled(reported, "workspace_sidebar_v2")).toBe(true);
    expect(isFeatureEnabled(reported, "pull_requests_v2")).toBe(true);
    expect(
      activeUiFeatureOverrides(reported).map(({ feature, value }) => [feature, value]),
    ).toEqual([
      ["workspace_sidebar_v2", true],
      ["pull_requests_v2", true],
    ]);
  });

  it.each([
    { served: false, override: true },
    { served: true, override: false },
  ])(
    "overrides Terminal theme colors from $served to $override and back to the server's value",
    ({ served, override }) => {
      const reported = info({ quick_pick_palette: true, terminal_theme_colors: served });
      expect(isFeatureEnabled(reported, "terminal_theme_colors")).toBe(served);
      expect(writeUiFeatureOverride("terminal_theme_colors", override)).toBe(true);
      expect(isFeatureEnabled(reported, "terminal_theme_colors")).toBe(override);
      expect(
        activeUiFeatureOverrides(reported).map(({ feature, value }) => [feature, value]),
      ).toEqual([["terminal_theme_colors", override]]);
      expect(writeUiFeatureOverride("terminal_theme_colors", null)).toBe(true);
      expect(isFeatureEnabled(reported, "terminal_theme_colors")).toBe(served);
    },
  );

  it.each([
    { served: false, override: true },
    { served: true, override: false },
  ])(
    "overrides Files tree auto-refresh from $served to $override and back to the server's value",
    ({ served, override }) => {
      const reported = info({ quick_pick_palette: true, files_tree_auto_refresh: served });
      expect(isFeatureEnabled(reported, "files_tree_auto_refresh")).toBe(served);
      expect(writeUiFeatureOverride("files_tree_auto_refresh", override)).toBe(true);
      expect(isFeatureEnabled(reported, "files_tree_auto_refresh")).toBe(override);
      expect(
        activeUiFeatureOverrides(reported).map(({ feature, value }) => [feature, value]),
      ).toEqual([["files_tree_auto_refresh", override]]);
      expect(writeUiFeatureOverride("files_tree_auto_refresh", null)).toBe(true);
      expect(isFeatureEnabled(reported, "files_tree_auto_refresh")).toBe(served);
    },
  );

  it("gives floating panes no override of its own", () => {
    localStorage.setItem(key, JSON.stringify({ floating_panes: true }));
    expect(readUiFeatureOverrides()).toEqual({});
    expect(writeUiFeatureOverride("floating_panes", true)).toBe(false);
    const reported = info({ quick_pick_palette: true, floating_panes: false });
    expect(isFeatureEnabled(reported, "floating_panes")).toBe(false);
  });

  it("keeps sharp corners when a browser turns on Workspace sidebar v2", () => {
    // The server's floating_panes stands whatever the sidebar override is.
    const reported = info({
      quick_pick_palette: true,
      workspace_sidebar_v2: false,
      floating_panes: false,
    });
    expect(writeUiFeatureOverride("workspace_sidebar_v2", true)).toBe(true);
    expect(isFeatureEnabled(reported, "workspace_sidebar_v2")).toBe(true);
    expect(isFeatureEnabled(reported, "floating_panes")).toBe(false);
  });

  it("opens pull requests in Omnigent with a browser's Pull Requests v2, as the server would", () => {
    // The server's v2 is off and its click policy follows it.
    const reported = info({
      quick_pick_palette: true,
      pull_requests_v2: false,
      pull_request_open_in_omnigent: false,
    });
    expect(writeUiFeatureOverride("pull_requests_v2", true)).toBe(true);
    expect(isFeatureEnabled(reported, "pull_request_open_in_omnigent")).toBe(true);
    expect(writeUiFeatureOverride("pull_requests_v2", null)).toBe(true);
    expect(isFeatureEnabled(reported, "pull_request_open_in_omnigent")).toBe(false);
  });

  it.each([
    { leader: true, follower: false, override: false },
    { leader: false, follower: true, override: true },
    { leader: false, follower: true, override: false },
  ])(
    "a follower keeps the server's value where the server set it explicitly: %o",
    ({ leader, follower, override }) => {
      // Values that differ prove the server set pull_request_open_in_omnigent itself.
      const reported = info({
        quick_pick_palette: true,
        pull_requests_v2: leader,
        pull_request_open_in_omnigent: follower,
      });
      expect(writeUiFeatureOverride("pull_requests_v2", override)).toBe(true);
      expect(isFeatureEnabled(reported, "pull_requests_v2")).toBe(override);
      expect(isFeatureEnabled(reported, "pull_request_open_in_omnigent")).toBe(follower);
    },
  );

  it("can't tell an explicit follower equal to its leader, so the override drives it", () => {
    // `-pull_requests_v2,-pull_request_open_in_omnigent` reaches the page just as following does.
    const reported = info({
      quick_pick_palette: true,
      pull_requests_v2: false,
      pull_request_open_in_omnigent: false,
    });
    expect(writeUiFeatureOverride("pull_requests_v2", true)).toBe(true);
    expect(isFeatureEnabled(reported, "pull_request_open_in_omnigent")).toBe(true);
  });

  it("follows the leader's override only with the palette on and both flags reported", () => {
    expect(writeUiFeatureOverride("pull_requests_v2", true)).toBe(true);
    const both = { pull_requests_v2: false, pull_request_open_in_omnigent: false };
    const follower = "pull_request_open_in_omnigent";
    expect(isFeatureEnabled(info({ ...both, quick_pick_palette: false }), follower)).toBe(false);
    expect(isFeatureEnabled(info({ quick_pick_palette: true, [follower]: false }), follower)).toBe(
      false,
    );
    expect(isFeatureEnabled(info({ ...both, quick_pick_palette: true }), follower)).toBe(true);
  });

  it("does not read or write without a server identity", () => {
    localStorage.setItem(key, '{"canvas":true}');
    vi.mocked(getOmnigentServerIdentity).mockReturnValue(null);
    expect(canOverrideUiFeatures()).toBe(false);
    expect(readUiFeatureOverrides()).toEqual({});
    expect(writeUiFeatureOverride("canvas", false)).toBe(false);
    expect(clearUiFeatureOverrides()).toBe(false);
    expect(localStorage.getItem(key)).toBe('{"canvas":true}');
  });

  it("handles storage failures and preserves the prior choice on failed writes", () => {
    const read = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("denied");
    });
    expect(readUiFeatureOverrides()).toEqual({});
    expect(writeUiFeatureOverride("canvas", true)).toBe(false);
    read.mockRestore();
    expect(writeUiFeatureOverride("canvas", true)).toBe(true);
    const saved = localStorage.getItem(key);
    expect(readUiFeatureOverrides()).toEqual({ canvas: true });
    const write = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("denied");
    });
    expect(writeUiFeatureOverride("canvas", false)).toBe(false);
    write.mockRestore();
    expect(localStorage.getItem(key)).toBe(saved);
    expect(readUiFeatureOverrides()).toEqual({ canvas: true });
    vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => {
      throw new Error("denied");
    });
    expect(writeUiFeatureOverride("canvas", null)).toBe(false);
    expect(clearUiFeatureOverrides()).toBe(false);
    expect(localStorage.getItem(key)).toBe(saved);
    expect(readUiFeatureOverrides()).toEqual({ canvas: true });
  });

  it("offers bootstrap only when QuickPick is reported, effectively off, and scoped", () => {
    const off = info({ quick_pick_palette: false });
    const on = info({ quick_pick_palette: true });
    expect(canBootstrapQuickPick("loading")).toBe(false);
    expect(canBootstrapQuickPick(info({}))).toBe(false);
    expect(canBootstrapQuickPick(off)).toBe(true);
    expect(canBootstrapQuickPick(on)).toBe(false);
    expect(writeUiFeatureOverride("quick_pick_palette", true)).toBe(true);
    expect(canBootstrapQuickPick(off)).toBe(false);
    expect(writeUiFeatureOverride("quick_pick_palette", false)).toBe(true);
    expect(canBootstrapQuickPick(on)).toBe(true);
    vi.mocked(getOmnigentServerIdentity).mockReturnValue(null);
    expect(canBootstrapQuickPick(off)).toBe(false);
  });

  it("gates other overrides on the effective reported QuickPick value", () => {
    localStorage.setItem(
      key,
      JSON.stringify({ quick_pick_palette: true, canvas: true, session_overview: false }),
    );
    const features = { quick_pick_palette: false, canvas: false, session_overview: true };
    expect(isFeatureEnabled("loading", "quick_pick_palette")).toBe(false);
    expect(isFeatureEnabled(info(features), "quick_pick_palette")).toBe(true);
    expect(isFeatureEnabled(info(features), "canvas")).toBe(true);
    expect(isFeatureEnabled(info(features), "session_overview")).toBe(false);
    expect(
      activeUiFeatureOverrides(info(features)).map(({ feature, value }) => [feature, value]),
    ).toEqual([
      ["quick_pick_palette", true],
      ["canvas", true],
      ["session_overview", false],
    ]);

    expect(writeUiFeatureOverride("quick_pick_palette", false)).toBe(true);
    expect(
      isFeatureEnabled(info({ ...features, quick_pick_palette: true }), "quick_pick_palette"),
    ).toBe(false);
    expect(isFeatureEnabled(info({ ...features, quick_pick_palette: true }), "canvas")).toBe(false);
    expect(
      isFeatureEnabled(info({ ...features, quick_pick_palette: true }), "session_overview"),
    ).toBe(true);
    expect(activeUiFeatureOverrides(info({ ...features, quick_pick_palette: true }))).toEqual([]);

    expect(writeUiFeatureOverride("quick_pick_palette", true)).toBe(true);
    expect(isFeatureEnabled(info({ canvas: false }), "quick_pick_palette")).toBe(false);
    expect(isFeatureEnabled(info({ canvas: false }), "canvas")).toBe(false);
    expect(activeUiFeatureOverrides(info({ canvas: false }))).toEqual([]);
    expect(writeUiFeatureOverride("quick_pick_palette", null)).toBe(true);
    expect(isFeatureEnabled(info(features), "quick_pick_palette")).toBe(false);
    expect(
      isFeatureEnabled(info({ ...features, quick_pick_palette: true }), "quick_pick_palette"),
    ).toBe(true);
  });

  it("applies only listed and reported flags with the palette enabled", () => {
    localStorage.setItem(
      key,
      JSON.stringify({
        canvas: true,
        session_overview: false,
        usage_page: true,
      }),
    );
    const features = {
      quick_pick_palette: true,
      canvas: false,
      session_overview: true,
      usage_page: false,
    };
    expect(isFeatureEnabled("loading", "canvas")).toBe(false);
    expect(isFeatureEnabled(info(features), "canvas")).toBe(true);
    expect(isFeatureEnabled(info(features), "session_overview")).toBe(false);
    expect(isFeatureEnabled(info(features), "usage_page")).toBe(false);
    expect(isFeatureEnabled(info(features), "quick_pick_palette")).toBe(true);
    expect(isFeatureEnabled(info({ quick_pick_palette: true }), "canvas")).toBe(false);
    expect(isFeatureEnabled(info({ ...features, quick_pick_palette: false }), "canvas")).toBe(
      false,
    );
    expect(
      activeUiFeatureOverrides(info(features)).map(({ feature, value }) => [feature, value]),
    ).toEqual([
      ["canvas", true],
      ["session_overview", false],
    ]);
    expect(activeUiFeatureOverrides(info({ ...features, quick_pick_palette: false }))).toEqual([]);
    expect(activeUiFeatureOverrides(info({ quick_pick_palette: true }))).toEqual([]);
    expect(writeUiFeatureOverride("canvas", null)).toBe(true);
    expect(isFeatureEnabled(info(features), "canvas")).toBe(false);
    expect(isFeatureEnabled(info({ ...features, canvas: true }), "canvas")).toBe(true);
  });
});
