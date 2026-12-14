import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { SessionStateBadge } from "./SessionStateBadge";
import type { SessionState } from "@/hooks/useSessionState";
import { TERMINAL_PROMPT_BLOCKED_ON } from "@/lib/events";

function renderBadge(state: SessionState) {
  return render(
    <TooltipProvider>
      <SessionStateBadge state={state} />
    </TooltipProvider>,
  );
}

afterEach(cleanup);

describe("SessionStateBadge — per-state rendering", () => {
  it("renders awaiting as a 'Needs response' tag with a count-aware accessible label", () => {
    renderBadge({ kind: "awaiting", count: 3 });
    const badge = screen.getByTestId("session-state-badge");
    expect(badge).toHaveAttribute("data-state", "awaiting");
    expect(badge).toHaveAttribute("aria-label", "3 approval prompts waiting");
    // The approval indicator is a visible text tag (not an icon-only dot), so
    // it reads as "Needs response" at a glance in the row.
    expect(badge).toHaveTextContent("Needs response");
    // Light-mode amber text on its tinted fill is 3.9:1; the darker shade reaches 4.5:1 or more.
    expect(screen.getByText("Needs response")).toHaveClass("text-[#8f5c0a]", "dark:text-warning");
  });

  it("names the terminal prompt when no web card exists", () => {
    renderBadge({ kind: "awaiting", count: 0, terminalReason: "permission prompt" });
    const badge = screen.getByTestId("session-state-badge");
    expect(badge).toHaveTextContent("Needs response");
    expect(badge).toHaveAttribute(
      "aria-label",
      "Waiting for you in the agent's terminal (permission prompt)",
    );
  });

  it("hedges a terminal prompt the runner inferred from the screen", () => {
    renderBadge({ kind: "awaiting", count: 0, terminalReason: TERMINAL_PROMPT_BLOCKED_ON });
    const badge = screen.getByTestId("session-state-badge");
    expect(badge).toHaveTextContent("May need input");
    expect(badge).toHaveAttribute("aria-label", "May need your input in the agent's terminal");
  });

  it("uses singular wording when only one prompt is pending", () => {
    renderBadge({ kind: "awaiting", count: 1 });
    expect(screen.getByTestId("session-state-badge")).toHaveAttribute(
      "aria-label",
      "1 approval prompt waiting",
    );
  });

  it("renders running with a spinning grey spinner", () => {
    const { container } = renderBadge({ kind: "running" });
    const badge = screen.getByTestId("session-state-badge");
    expect(badge).toHaveAttribute("data-state", "running");
    // The running indicator is a grey spinner; a missing spinner
    // (or the old success-tone dot grid) means it regressed.
    const spinner = container.querySelector('[data-testid="running-dot"]');
    expect(spinner).not.toBeNull();
    expect(spinner?.getAttribute("class")).toContain("animate-spin");
    expect(spinner?.getAttribute("class")).toContain("text-muted-foreground");
    expect(spinner?.getAttribute("class")).toContain("size-3");
    expect(container.querySelector(".bg-success")).toBeNull();
  });

  it("renders background work as a static terminal icon with its own label", () => {
    const { container } = renderBadge({ kind: "running", background: true });
    const badge = screen.getByTestId("session-state-badge");
    expect(badge).toHaveAttribute("data-state", "running");
    expect(badge).toHaveAttribute("aria-label", "Working in the background");
    // A dev server left running between turns must not show the busy-turn spinner.
    expect(container.querySelector('[data-testid="running-dot"]')).toBeNull();
    expect(container.querySelector(".animate-spin")).toBeNull();
    const icon = container.querySelector("svg.lucide-square-terminal");
    expect(icon).toHaveClass("size-3.5", "shrink-0", "text-muted-foreground");
    expect(icon).toHaveAttribute("aria-hidden", "true");
  });

  it("renders starting with the same spinner as running and its own label", () => {
    const { container } = renderBadge({ kind: "starting" });
    const badge = screen.getByTestId("session-state-badge");
    expect(badge).toHaveAttribute("data-state", "starting");
    expect(badge).toHaveAttribute("aria-label", "Session starting up");
    const spinner = container.querySelector('[data-testid="running-dot"]');
    expect(spinner).not.toBeNull();
    expect(spinner?.getAttribute("class")).toContain("animate-spin");
  });

  it("renders unseen messages as a solid (non-pulsing) brand-pink dot", () => {
    const { container } = renderBadge({ kind: "unseen" });
    const badge = screen.getByTestId("session-state-badge");
    expect(badge).toHaveAttribute("aria-label", "New messages");
    expect(badge).toHaveAttribute("data-state", "unseen");
    // Unread reuses the brand-pink token but stays static; the pulsing
    // variant (running-pulse-dot) is reserved for the running state.
    const dot = container.querySelector(".bg-brand-accent");
    expect(dot).not.toBeNull();
    expect(dot?.getAttribute("class")).toContain("size-1.5");
    expect(dot?.getAttribute("class")).not.toContain("running-pulse-dot");
    expect(container.querySelector(".bg-info")).toBeNull();
  });

  it("renders a static CircleAlert in the same destructive color as error text", () => {
    const { container } = renderBadge({ kind: "error" });
    const badge = screen.getByRole("img", { name: "Latest message is an error" });
    expect(badge).toHaveAttribute("data-state", "error");
    const icon = container.querySelector("svg.lucide-circle-alert");
    expect(icon).toHaveClass("size-3.5", "shrink-0", "text-destructive");
    expect(icon).toHaveAttribute("aria-hidden", "true");
    expect(icon).not.toHaveClass("animate-spin", "animate-pulse", "text-brand-accent");
  });

  it("renders a host disconnect as a neutral outline dot", () => {
    const { container } = renderBadge({ kind: "disconnected" });
    const badge = screen.getByRole("img", { name: "Host disconnected" });
    expect(badge).toHaveAttribute("data-state", "disconnected");
    expect(container.querySelector("svg")).toBeNull();
    expect(badge.firstElementChild).toHaveClass(
      "size-2",
      "rounded-full",
      "border",
      "border-muted-foreground",
    );
  });

  it("renders idle-stopped as a muted unplug icon telling the viewer a send restarts it", () => {
    const { container } = renderBadge({ kind: "idle_stopped", canRestart: true });
    const badge = screen.getByRole("img", {
      name: "Agent stopped after being idle. Your next message restarts it.",
    });
    expect(badge).toHaveAttribute("data-state", "idle_stopped");
    const icon = container.querySelector("svg.lucide-unplug");
    expect(icon).toHaveClass("size-3.5", "shrink-0", "text-muted-foreground");
    expect(icon).toHaveAttribute("aria-hidden", "true");
  });

  it("drops the restart line for a read-only viewer, who can't send one", () => {
    renderBadge({ kind: "idle_stopped", canRestart: false });
    expect(screen.getByRole("img", { name: "Agent stopped after being idle" })).toHaveAttribute(
      "data-state",
      "idle_stopped",
    );
    expect(
      screen.queryByRole("img", {
        name: "Agent stopped after being idle. Your next message restarts it.",
      }),
    ).toBeNull();
  });
});
