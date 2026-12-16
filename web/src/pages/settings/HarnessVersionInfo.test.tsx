import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { HarnessVersions } from "@/hooks/useHarnessReport";
import type { HarnessReportRow, HarnessVersionView } from "@/lib/harnessReport";
import { HarnessVersionCheck, HarnessVersionFooter } from "@/pages/settings/HarnessVersionInfo";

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

describe("HarnessVersionFooter", () => {
  it("shows the installed version on the left and the attention badge with Update on the right", () => {
    renderWithTooltips(<HarnessVersionFooter version={view()} />);
    expect(screen.getByText("v2.1.160")).toBeTruthy();
    expect(screen.getByText("Below minimum (needs 2.1.161)")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Update Claude" })).toBeTruthy();
  });

  it("shows the installed version alone when nothing needs attention, without claiming up to date", () => {
    renderWithTooltips(
      <HarnessVersionFooter
        version={view({ row: row({ status: "ok", minimum_version: null, can_update: false }) })}
      />,
    );
    expect(screen.getByText("v2.1.160")).toBeTruthy();
    expect(screen.queryByText(/up to date/i)).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("offers no Update action for a row the host cannot update", () => {
    renderWithTooltips(
      <HarnessVersionFooter
        version={view({
          row: row({
            can_update: false,
            status: "update-available",
            latest_version: "0.170.0",
          }),
        })}
      />,
    );
    expect(screen.getByText("Update available 0.170.0")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Update/ })).toBeNull();
  });

  it("renders nothing for an uninstalled harness", () => {
    const { container } = renderWithTooltips(
      <HarnessVersionFooter
        version={view({
          row: row({ status: "missing", installed_version: null, can_update: false }),
        })}
      />,
    );
    expect(container.textContent).toBe("");
  });

  it("gives the full badge text in a tooltip, since the badge may truncate", async () => {
    renderWithTooltips(<HarnessVersionFooter version={view()} />);
    fireEvent.focus(screen.getByText("Below minimum (needs 2.1.161)"));
    expect((await screen.findByRole("tooltip")).textContent).toBe("Below minimum (needs 2.1.161)");
  });

  it("runs the update without following the card link", () => {
    const onUpdate = vi.fn();
    renderWithTooltips(<HarnessVersionFooter version={view({ onUpdate })} />);
    const notCancelled = fireEvent.click(screen.getByRole("button", { name: "Update Claude" }));
    expect(onUpdate).toHaveBeenCalledTimes(1);
    expect(notCancelled).toBe(false);
  });

  it("disables the action and labels it while the update runs", () => {
    renderWithTooltips(<HarnessVersionFooter version={view({ updating: true })} />);
    const button = screen.getByRole("button", { name: "Updating Claude" }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
  });

  it("offers Update anyway when sessions are running, and reports the count", () => {
    const onUpdateAnyway = vi.fn();
    renderWithTooltips(
      <HarnessVersionFooter version={view({ busy: { runningSessions: 2 }, onUpdateAnyway })} />,
    );
    expect(screen.getByRole("alert").textContent).toContain("2 sessions are running");
    fireEvent.click(screen.getByRole("button", { name: "Update anyway" }));
    expect(onUpdateAnyway).toHaveBeenCalledTimes(1);
  });

  it("shows a failed update once, in plain words", () => {
    renderWithTooltips(
      <HarnessVersionFooter version={view({ failure: "the installer exited with 1" })} />,
    );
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

  it("puts the check time in the accessible description, not in loose text", () => {
    renderWithTooltips(
      <HarnessVersionCheck
        versions={versions({ checkedAt: new Date(2026, 0, 1, 9, 5).getTime() })}
      />,
    );
    const button = screen.getByRole("button", { name: "Check for updates" });
    expect(button.getAttribute("aria-description")).toBe("Checked 09:05");
    expect(screen.queryByText(/^Checked/)).toBeNull();
  });

  it("shows the check time in the tooltip", async () => {
    renderWithTooltips(
      <HarnessVersionCheck
        versions={versions({ checkedAt: new Date(2026, 0, 1, 9, 5).getTime() })}
      />,
    );
    fireEvent.focus(screen.getByRole("button", { name: "Check for updates" }));
    expect((await screen.findByRole("tooltip")).textContent).toContain("Checked 09:05");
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
