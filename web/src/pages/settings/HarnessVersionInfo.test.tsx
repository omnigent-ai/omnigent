import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { HarnessVersions } from "@/hooks/useHarnessReport";
import type { HarnessReportRow, HarnessVersionView } from "@/lib/harnessReport";
import {
  HarnessVersionCheck,
  HarnessVersionInfo,
  HarnessVersionNotice,
} from "@/pages/settings/HarnessVersionInfo";

afterEach(() => cleanup());

function renderWithTooltips(ui: ReactElement) {
  return render(<TooltipProvider delayDuration={0}>{ui}</TooltipProvider>);
}

function row(overrides: Partial<HarnessReportRow> = {}): HarnessReportRow {
  return {
    harness: "claude",
    display: "Claude",
    installed_version: "2.1.160",
    minimum_version: "2.1.161",
    latest_version: null,
    latest_source: null,
    latest_error: null,
    status: "too-old",
    can_update: true,
    ...overrides,
  };
}

function view(overrides: Partial<HarnessVersionView> = {}): HarnessVersionView {
  return {
    row: row(),
    updating: false,
    busy: null,
    failure: null,
    onUpdate: vi.fn(),
    onUpdateAnyway: vi.fn(),
    ...overrides,
  };
}

function versions(overrides: Partial<HarnessVersions> = {}): HarnessVersions {
  return {
    enabled: true,
    hidden: false,
    checking: false,
    checkedAt: null,
    checkFailure: null,
    checkForUpdates: vi.fn(),
    forHarness: () => null,
    ...overrides,
  };
}

describe("HarnessVersionInfo", () => {
  it("shows the attention badge in place of the plain version, with one Update action", () => {
    renderWithTooltips(<HarnessVersionInfo version={view()} />);
    expect(screen.getByText("Below minimum (needs 2.1.161)")).toBeTruthy();
    expect(screen.queryByText("v2.1.160")).toBeNull();
    expect(screen.getByRole("button", { name: "Update Claude" })).toBeTruthy();
  });

  it("shows the installed version with a v prefix when nothing needs attention", () => {
    renderWithTooltips(
      <HarnessVersionInfo
        version={view({ row: row({ status: "ok", minimum_version: null, can_update: false }) })}
      />,
    );
    expect(screen.getByText("v2.1.160")).toBeTruthy();
    expect(screen.queryByText(/up to date/i)).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("offers no Update action for a row the host cannot update", () => {
    renderWithTooltips(
      <HarnessVersionInfo
        version={view({
          row: row({ can_update: false, status: "update-available", latest_version: "0.170.0" }),
        })}
      />,
    );
    expect(screen.getByText("Update available 0.170.0")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Update/ })).toBeNull();
  });

  it("renders nothing for a harness that is not installed", () => {
    const { container } = renderWithTooltips(
      <HarnessVersionInfo
        version={view({
          row: row({ status: "missing", installed_version: null, can_update: false }),
        })}
      />,
    );
    expect(container.textContent).toBe("");
  });

  it("names the installed version in a tooltip on the plain version", async () => {
    renderWithTooltips(
      <HarnessVersionInfo
        version={view({ row: row({ status: "ok", minimum_version: null, can_update: false }) })}
      />,
    );
    fireEvent.focus(screen.getByText("v2.1.160"));
    expect((await screen.findByRole("tooltip")).textContent).toBe("Installed version");
  });

  it("runs the update without following the card link", () => {
    const onUpdate = vi.fn();
    renderWithTooltips(<HarnessVersionInfo version={view({ onUpdate })} />);
    const notCancelled = fireEvent.click(screen.getByRole("button", { name: "Update Claude" }));
    expect(onUpdate).toHaveBeenCalledTimes(1);
    expect(notCancelled).toBe(false);
  });

  it("disables the action and labels it while the update runs", () => {
    renderWithTooltips(<HarnessVersionInfo version={view({ updating: true })} />);
    const button = screen.getByRole("button", { name: "Updating Claude" }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
  });
});

describe("HarnessVersionNotice", () => {
  it("renders nothing without a refused or failed update", () => {
    const { container } = render(<HarnessVersionNotice version={view()} />);
    expect(container.textContent).toBe("");
  });

  it("offers Update anyway when sessions are running, and reports the count", () => {
    const onUpdateAnyway = vi.fn();
    render(
      <HarnessVersionNotice version={view({ busy: { runningSessions: 2 }, onUpdateAnyway })} />,
    );
    expect(screen.getByRole("alert").textContent).toContain("2 sessions are running");
    fireEvent.click(screen.getByRole("button", { name: "Update anyway" }));
    expect(onUpdateAnyway).toHaveBeenCalledTimes(1);
  });

  it("shows a failed update once, in plain words, on its card", () => {
    render(<HarnessVersionNotice version={view({ failure: "the installer exited with 1" })} />);
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.getByRole("alert").textContent).toBe(
      "Couldn't update Claude: the installer exited with 1",
    );
  });
});

describe("HarnessVersionCheck", () => {
  it("renders nothing while the feature is off or the host predates the report", () => {
    const { container: off } = renderWithTooltips(
      <HarnessVersionCheck versions={versions({ enabled: false })} />,
    );
    expect(off.textContent).toBe("");
    cleanup();
    const { container: hidden } = renderWithTooltips(
      <HarnessVersionCheck versions={versions({ hidden: true })} />,
    );
    expect(hidden.textContent).toBe("");
  });

  it("runs the check from the header control", () => {
    const checkForUpdates = vi.fn();
    renderWithTooltips(<HarnessVersionCheck versions={versions({ checkForUpdates })} />);
    fireEvent.click(screen.getByRole("button", { name: "Check for updates" }));
    expect(checkForUpdates).toHaveBeenCalledTimes(1);
  });

  it("notes the clock time of the last check beside the control", () => {
    renderWithTooltips(
      <HarnessVersionCheck
        versions={versions({ checkedAt: new Date(2026, 0, 1, 9, 5).getTime() })}
      />,
    );
    expect(screen.getByText(/^Checked \d{2}:\d{2}$/)).toBeTruthy();
  });

  it("labels and disables the control while a check runs", () => {
    renderWithTooltips(<HarnessVersionCheck versions={versions({ checking: true })} />);
    const button = screen.getByRole("button", {
      name: "Checking for updates",
    }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
  });

  it("shows a check failure once, inline", () => {
    renderWithTooltips(
      <HarnessVersionCheck
        versions={versions({
          checkFailure: "Couldn't reach the package registry for 2 harnesses.",
        })}
      />,
    );
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.getByRole("alert").textContent).toContain("Couldn't reach the package registry");
  });
});
