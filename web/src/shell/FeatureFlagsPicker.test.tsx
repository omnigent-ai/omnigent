import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { resetUiFeatureOverridesForTests } from "@/lib/uiFeatureOverrides";
import {
  closeFeatureFlagsPicker,
  openFeatureFlagsPicker,
  replaceFeatureFlagsPicker,
  useFeatureFlagsPickerStore,
} from "@/store/featureFlagsPicker";
import { FeatureFlagsPicker } from "./FeatureFlagsPicker";

const touch = vi.hoisted(() => ({ client: false }));
vi.mock("@/hooks/useTouchClient", () => ({ useTouchClient: () => touch.client }));

const origin = window.location.origin;
const key = `omnigent:ui-feature-overrides:v1:${JSON.stringify(origin)}`;

function renderPicker(
  quickPick = true,
  features: Record<string, boolean> = { canvas: false, session_overview: true },
) {
  render(
    <CapabilitiesProvider
      info={{
        ...SERVER_INFO_OFFLINE_FALLBACK,
        features: { quick_pick_palette: quickPick, ...features },
      }}
    >
      <TooltipProvider>
        <FeatureFlagsPicker />
      </TooltipProvider>
    </CapabilitiesProvider>,
  );
  act(() => openFeatureFlagsPicker());
  return screen.getByRole("combobox", { name: "UI feature flags" });
}

function openCanvas() {
  const input = renderPicker();
  fireEvent.change(input, { target: { value: "canvas" } });
  fireEvent.keyDown(input, { key: "Enter" });
  return screen.getByRole("combobox", { name: "Choose a value" });
}

const reload = vi.fn();

beforeEach(() => {
  touch.client = false;
  reload.mockReset();
  vi.stubGlobal("location", { origin, reload });
  localStorage.clear();
  resetUiFeatureOverridesForTests();
});
afterEach(() => {
  cleanup();
  useFeatureFlagsPickerStore.setState({ open: false, replaced: false });
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
  resetUiFeatureOverridesForTests();
});

describe("FeatureFlagsPicker", () => {
  it("lists only reported features with their current choice", () => {
    renderPicker();
    expect(screen.getByRole("option", { name: /Canvas/ })).toHaveTextContent("Automatic (Off)");
    const overview = screen.getByRole("option", { name: /Session cost sidebar/ });
    expect(overview).toHaveTextContent("Automatic (On)");
    const systemName = within(overview).getByText("session_overview");
    expect(systemName).toHaveClass("text-sm", "text-muted-foreground");
    expect(systemName.parentElement).toHaveClass("flex-col");
    expect(systemName.parentElement).toBe(
      overview.querySelector('[data-slot="quick-pick-label"]')?.parentElement,
    );
    expect(screen.queryByRole("option", { name: /Sidebar grouping/ })).toBeNull();
    expect(screen.queryByRole("option", { name: "Clear all flag overrides" })).toBeNull();
  });

  it("lists Workspace sidebar v2 and Pull Requests v2, and no floating panes of its own", () => {
    renderPicker(true, {
      workspace_sidebar_v2: false,
      floating_panes: false,
      pull_requests_v2: false,
      workspace_api_server_access: true,
    });
    expect(screen.getByRole("option", { name: /^Workspace sidebar v2/ })).toHaveTextContent(
      "Automatic (Off)",
    );
    expect(screen.getByRole("option", { name: /Pull Requests v2/ })).toBeVisible();
    expect(screen.queryByRole("option", { name: /floating_panes/ })).toBeNull();
    const input = screen.getByRole("combobox", { name: "UI feature flags" });
    fireEvent.change(input, { target: { value: "Workspace sidebar v2" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByRole("option", { name: /Automatic \(Off\)/ })).toHaveTextContent(
      "Pane corners can float the panes as cards.",
    );
  });

  it.each<{ features: Record<string, boolean>; note: string }>([
    {
      features: { workspace_sidebar_v2: false, workspace_api_server_access: true },
      note: "The new page won't show without Workspace sidebar v2.",
    },
    {
      features: { workspace_sidebar_v2: true, workspace_api_server_access: false },
      note: "The new page won't show: this server has the workspace API off.",
    },
    {
      features: { workspace_sidebar_v2: true, spaces: true, workspace_api_server_access: true },
      note: "The new page won't show while this server has Spaces on.",
    },
  ])("says why Pull Requests v2 won't show: $note", ({ features, note }) => {
    const input = renderPicker(true, { pull_requests_v2: false, ...features });
    expect(screen.getByRole("option", { name: /Pull Requests v2/ })).toHaveTextContent(
      `Automatic (Off) · ${note}`,
    );
    fireEvent.change(input, { target: { value: "Pull Requests v2" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByText(`Pull Requests v2 · ${note}`)).toBeVisible();
  });

  it.each([false, true])(
    "says nothing more where the pages can show, and names touch devices where they can't (touch: %s)",
    (touchClient) => {
      touch.client = touchClient;
      const input = renderPicker(true, {
        pull_requests_v2: false,
        workspace_sidebar_v2: true,
        workspace_api_server_access: true,
      });
      const sidebarNote = "The tabbed sidebar won't show on touch devices.";
      const pageNote = "The new page won't show on touch devices.";
      const sidebar = screen.getByRole("option", { name: /^Workspace sidebar v2/ });
      const pullRequests = screen.getByRole("option", { name: /^Pull Requests v2/ });
      if (touchClient) {
        expect(sidebar).toHaveTextContent(`Automatic (On) · ${sidebarNote}`);
        expect(pullRequests).toHaveTextContent(`Automatic (Off) · ${pageNote}`);
      } else {
        expect(sidebar).not.toHaveTextContent("won't show");
        expect(pullRequests).not.toHaveTextContent("won't show");
      }
      fireEvent.change(input, { target: { value: "Pull Requests v2" } });
      fireEvent.keyDown(input, { key: "Enter" });
      const heading = touchClient ? `Pull Requests v2 · ${pageNote}` : "Pull Requests v2";
      expect(screen.getByText(heading, { exact: true })).toBeVisible();
    },
  );

  it("lists Terminal theme colors as Automatic (Off) and saves On", () => {
    const input = renderPicker(true, { terminal_theme_colors: false });
    const option = screen.getByRole("option", { name: /^Terminal theme colors/ });
    expect(option).toHaveTextContent("Automatic (Off)");
    expect(within(option).getByText("terminal_theme_colors")).toBeVisible();
    fireEvent.change(input, { target: { value: "Terminal theme colors" } });
    fireEvent.keyDown(input, { key: "Enter" });
    const values = screen.getByRole("combobox", { name: "Choose a value" });
    expect(screen.getByRole("option", { name: /Automatic \(Off\)/ })).toHaveTextContent(
      "Color terminal panes from the active theme",
    );
    fireEvent.change(values, { target: { value: "on" } });
    fireEvent.keyDown(values, { key: "Enter" });
    expect(localStorage.getItem(key)).toBe('{"terminal_theme_colors":true}');
    expect(reload).toHaveBeenCalledOnce();
  });

  it("hides clear all when stored choices are not in effect", () => {
    localStorage.setItem(key, '{"project_kanban":true,"unknown":true}');
    renderPicker();
    expect(screen.queryByRole("option", { name: "Clear all flag overrides" })).toBeNull();
  });

  it("offers clear all when an override equals the server value", () => {
    localStorage.setItem(key, '{"canvas":false}');
    renderPicker();
    expect(screen.getByRole("option", { name: "Clear all flag overrides" })).toBeVisible();
  });

  it("lists clear all last and clears the server entry before reloading", () => {
    localStorage.setItem(
      key,
      JSON.stringify({
        quick_pick_palette: true,
        canvas: true,
        session_overview: false,
        unknown: true,
      }),
    );
    const input = renderPicker(false);
    const options = screen.getAllByRole("option");
    expect(options.at(-1)).toHaveTextContent("Clear all flag overrides");
    fireEvent.change(input, { target: { value: "canvas" } });
    expect(screen.queryByRole("option", { name: "Clear all flag overrides" })).toBeNull();
    fireEvent.change(input, { target: { value: "clear all" } });
    let savedAtReload: string | null | undefined;
    reload.mockImplementation(() => {
      savedAtReload = localStorage.getItem(key);
    });
    fireEvent.click(screen.getByRole("option", { name: "Clear all flag overrides" }));
    expect(localStorage.getItem(key)).toBeNull();
    expect(reload).toHaveBeenCalledOnce();
    expect(savedAtReload).toBeNull();
  });

  it("shows a failure without reloading when clear all is refused", () => {
    const saved = '{"canvas":true}';
    localStorage.setItem(key, saved);
    renderPicker();
    vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => {
      throw new Error("denied");
    });
    fireEvent.click(screen.getByRole("option", { name: "Clear all flag overrides" }));
    expect(screen.getByText("Couldn't clear the flag overrides.")).toHaveAttribute(
      "role",
      "status",
    );
    expect(localStorage.getItem(key)).toBe(saved);
    expect(reload).not.toHaveBeenCalled();
  });

  it("opens when QuickPick is enabled by an override and lists its own setting", () => {
    localStorage.setItem(key, '{"quick_pick_palette":true}');
    renderPicker(false);
    expect(screen.getByRole("option", { name: /QuickPick command palette/ })).toHaveTextContent(
      "On",
    );
  });

  it.each([
    { label: /^Off/, stored: '{"quick_pick_palette":false}' },
    { label: /^Automatic \(Off\)/, stored: null },
  ])("returns QuickPick to $label and reloads", ({ label, stored }) => {
    localStorage.setItem(key, '{"quick_pick_palette":true}');
    renderPicker(false);
    fireEvent.click(screen.getByRole("option", { name: /QuickPick command palette/ }));
    fireEvent.click(screen.getByRole("option", { name: label }));
    expect(localStorage.getItem(key)).toBe(stored);
    expect(reload).toHaveBeenCalledOnce();
  });

  it.each([
    { stored: null, label: /^Automatic \(Off\)/ },
    { stored: '{"canvas":true}', label: /^On/ },
    { stored: '{"canvas":false}', label: /^Off/ },
  ])(
    "returns without saving or reloading when the current choice is selected",
    ({ stored, label }) => {
      if (stored !== null) localStorage.setItem(key, stored);
      openCanvas();
      const write = vi.spyOn(Storage.prototype, "setItem");
      const remove = vi.spyOn(Storage.prototype, "removeItem");
      fireEvent.click(screen.getByRole("option", { name: label }));
      expect(screen.getByRole("combobox", { name: "UI feature flags" })).toBeVisible();
      expect(write).not.toHaveBeenCalled();
      expect(remove).not.toHaveBeenCalled();
      expect(reload).not.toHaveBeenCalled();
      expect(localStorage.getItem(key)).toBe(stored);
    },
  );

  it("writes a choice and reloads the page", () => {
    const input = openCanvas();
    expect(screen.getByRole("option", { name: /Automatic \(Off\)/ })).toHaveTextContent(
      "A Canvas page",
    );
    let savedAtReload: string | null = null;
    reload.mockImplementation(() => {
      savedAtReload = localStorage.getItem(key);
    });
    fireEvent.change(input, { target: { value: "on" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(localStorage.getItem(key)).toBe('{"canvas":true}');
    expect(reload).toHaveBeenCalledOnce();
    expect(savedAtReload).toBe('{"canvas":true}');
  });

  it.each([
    { label: /^Off/, stored: '{"canvas":false}' },
    { label: /^Automatic \(Off\)/, stored: null },
  ])("saves $label and reloads from an existing override", ({ label, stored }) => {
    localStorage.setItem(key, '{"canvas":true}');
    openCanvas();
    expect(screen.getByRole("option", { name: /^On/ })).toHaveTextContent("Current");
    fireEvent.click(screen.getByRole("option", { name: label }));
    expect(localStorage.getItem(key)).toBe(stored);
    expect(reload).toHaveBeenCalledOnce();
  });

  it("reopens on the flags page after closing from a choices page", async () => {
    openCanvas();
    const write = vi.spyOn(Storage.prototype, "setItem");
    const remove = vi.spyOn(Storage.prototype, "removeItem");
    act(() => closeFeatureFlagsPicker());
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(write).not.toHaveBeenCalled();
    expect(remove).not.toHaveBeenCalled();
    expect(reload).not.toHaveBeenCalled();
    expect(localStorage.getItem(key)).toBeNull();
    act(() => openFeatureFlagsPicker());
    expect(screen.getByRole("combobox", { name: "UI feature flags" })).toBeInTheDocument();
  });

  it("disappears immediately when replaced and reopens on the flags page", () => {
    openCanvas();
    const write = vi.spyOn(Storage.prototype, "setItem");
    const remove = vi.spyOn(Storage.prototype, "removeItem");
    act(() => replaceFeatureFlagsPicker());
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(write).not.toHaveBeenCalled();
    expect(remove).not.toHaveBeenCalled();
    expect(reload).not.toHaveBeenCalled();
    expect(localStorage.getItem(key)).toBeNull();
    act(() => openFeatureFlagsPicker());
    expect(screen.getByRole("combobox", { name: "UI feature flags" })).toBeInTheDocument();
  });

  it("shows a failure and does not reload if storage refuses the write", () => {
    const input = openCanvas();
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("denied");
    });
    fireEvent.change(input, { target: { value: "on" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByText("Couldn't change Canvas.")).toHaveAttribute("role", "status");
    expect(reload).not.toHaveBeenCalled();
  });
});
