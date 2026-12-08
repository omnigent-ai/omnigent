// Each UI flag override reaches the hooks that read its flag, and Automatic gives the server's.

import { renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { resetUiFeatureOverridesForTests, writeUiFeatureOverride } from "@/lib/uiFeatureOverrides";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import { usePaneCorners } from "@/shell/useFloatingPanes";
import { useTabsSidebar } from "@/shell/useTabsSidebar";

vi.mock("@/hooks/useTouchClient", () => ({ useTouchClient: () => false }));

function readers(features: Record<string, boolean>) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <CapabilitiesProvider
      info={{
        ...SERVER_INFO_OFFLINE_FALLBACK,
        features: { quick_pick_palette: true, ...features },
      }}
    >
      {children}
    </CapabilitiesProvider>
  );
  return renderHook(
    () => ({
      tabsSidebar: useTabsSidebar(),
      paneCorners: usePaneCorners(),
      pullRequestsV2: usePullRequestsV2(),
    }),
    { wrapper },
  ).result.current;
}

const ALL_OFF = { workspace_sidebar_v2: false, floating_panes: false, pull_requests_v2: false };

beforeEach(() => {
  localStorage.clear();
  resetUiFeatureOverridesForTests();
});
afterEach(() => {
  localStorage.clear();
  resetUiFeatureOverridesForTests();
});

describe("UI flag overrides where the flags are read", () => {
  it("turns on the tabs sidebar with its floating panes on a server with both off", () => {
    expect(readers(ALL_OFF)).toMatchObject({
      tabsSidebar: false,
      paneCorners: { available: false, floating: false },
    });
    writeUiFeatureOverride("workspace_sidebar_v2", true);
    expect(readers(ALL_OFF)).toMatchObject({
      tabsSidebar: true,
      // Pane corners' Automatic now gives Floating panes, and a device choice can still opt out.
      paneCorners: { available: true, policyFloating: true, floating: true },
    });
  });

  it("keeps sharp corners where the server set floating panes off with the sidebar on", () => {
    writeUiFeatureOverride("workspace_sidebar_v2", true);
    expect(
      readers({ ...ALL_OFF, workspace_sidebar_v2: true, floating_panes: false }),
    ).toMatchObject({ tabsSidebar: true, paneCorners: { policyFloating: false, floating: false } });
  });

  it("turns the sidebar and its panes off on a server with them on", () => {
    writeUiFeatureOverride("workspace_sidebar_v2", false);
    const served = { workspace_sidebar_v2: true, floating_panes: true, pull_requests_v2: true };
    expect(readers(served)).toMatchObject({
      tabsSidebar: false,
      paneCorners: { available: false, floating: false },
      pullRequestsV2: false,
    });
  });

  it("shows Pull Requests v2 with both overrides on, and the server's choice on Automatic", () => {
    writeUiFeatureOverride("pull_requests_v2", true);
    expect(readers(ALL_OFF).pullRequestsV2).toBe(false);
    writeUiFeatureOverride("workspace_sidebar_v2", true);
    expect(readers(ALL_OFF).pullRequestsV2).toBe(true);
    writeUiFeatureOverride("pull_requests_v2", null);
    writeUiFeatureOverride("workspace_sidebar_v2", null);
    expect(readers(ALL_OFF)).toMatchObject({ tabsSidebar: false, pullRequestsV2: false });
  });
});
