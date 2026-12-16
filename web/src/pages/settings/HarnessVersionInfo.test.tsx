import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { HarnessVersions } from "@/hooks/useHarnessReport";
import type { HarnessReportRow, HarnessVersionView } from "@/lib/harnessReport";
import { HarnessVersionCheck, HarnessVersionInfo } from "@/pages/settings/HarnessVersionInfo";

afterEach(() => cleanup());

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
  it("shows the installed version, the minimum it must reach, and one Update button", () => {
    render(<HarnessVersionInfo version={view()} />);
    expect(screen.getByText("2.1.160")).toBeTruthy();
    expect(screen.getByText("Below minimum (needs 2.1.161)")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Update" })).toBeTruthy();
  });

  it("shows no Update button for a row the host cannot update", () => {
    render(
      <HarnessVersionInfo
        version={view({ row: row({ can_update: false, status: "update-available" }) })}
      />,
    );
    expect(screen.queryByRole("button", { name: "Update" })).toBeNull();
  });

  it("shows nothing new for a harness that is not installed", () => {
    const { container } = render(
      <HarnessVersionInfo
        version={view({
          row: row({ status: "missing", installed_version: null, can_update: false }),
        })}
      />,
    );
    expect(container.firstChild).toBeNull();
  });

  it("never says up to date", () => {
    render(
      <HarnessVersionInfo
        version={view({ row: row({ status: "ok", minimum_version: null, can_update: false }) })}
      />,
    );
    expect(screen.getByText("2.1.160")).toBeTruthy();
    expect(screen.queryByText(/up to date/i)).toBeNull();
  });

  it("runs the update without following the card link", () => {
    const onUpdate = vi.fn();
    render(<HarnessVersionInfo version={view({ onUpdate })} />);
    const notCancelled = fireEvent.click(screen.getByRole("button", { name: "Update" }));
    expect(onUpdate).toHaveBeenCalledTimes(1);
    expect(notCancelled).toBe(false);
  });

  it("offers Update anyway when sessions are running, and reports the count", () => {
    const onUpdateAnyway = vi.fn();
    render(<HarnessVersionInfo version={view({ busy: { runningSessions: 2 }, onUpdateAnyway })} />);
    expect(screen.getByRole("alert").textContent).toContain("2 sessions are running");
    fireEvent.click(screen.getByRole("button", { name: "Update anyway" }));
    expect(onUpdateAnyway).toHaveBeenCalledTimes(1);
  });

  it("shows a failed update once, in plain words, on its row", () => {
    render(<HarnessVersionInfo version={view({ failure: "the installer exited with 1" })} />);
    expect(screen.getByRole("alert").textContent).toBe(
      "Couldn't update Claude: the installer exited with 1",
    );
  });

  it("disables the button while its update runs", () => {
    render(<HarnessVersionInfo version={view({ updating: true })} />);
    const button = screen.getByRole("button", { name: "Updating…" }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
  });
});

describe("HarnessVersionCheck", () => {
  it("renders nothing while the feature is off or the host predates the report", () => {
    const { container: off } = render(
      <HarnessVersionCheck versions={versions({ enabled: false })} />,
    );
    expect(off.firstChild).toBeNull();
    cleanup();
    const { container: hidden } = render(
      <HarnessVersionCheck versions={versions({ hidden: true })} />,
    );
    expect(hidden.firstChild).toBeNull();
  });

  it("runs the check from the header button", () => {
    const checkForUpdates = vi.fn();
    render(<HarnessVersionCheck versions={versions({ checkForUpdates })} />);
    fireEvent.click(screen.getByRole("button", { name: "Check for updates" }));
    expect(checkForUpdates).toHaveBeenCalledTimes(1);
  });

  it("notes the clock time of the last check", () => {
    render(
      <HarnessVersionCheck
        versions={versions({ checkedAt: new Date(2026, 0, 1, 9, 5).getTime() })}
      />,
    );
    expect(screen.getByText(/^Checked \d{2}:\d{2}$/)).toBeTruthy();
  });

  it("disables the button and says so while a check runs", () => {
    render(<HarnessVersionCheck versions={versions({ checking: true })} />);
    const button = screen.getByRole("button", { name: "Checking…" }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
  });

  it("shows a check failure once, inline", () => {
    render(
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
