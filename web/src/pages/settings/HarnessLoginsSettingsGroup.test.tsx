import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { HarnessLoginsSettingsGroup, parsePastedExpiry } from "./HarnessLoginsSettingsGroup";
import type * as HarnessLoginsModule from "@/lib/harnessLogins";

const api = vi.hoisted(() => ({
  statuses: {} as Record<string, unknown>,
  connect: vi.fn(),
  disconnect: vi.fn(),
  startLogin: vi.fn(),
  submitCode: vi.fn(),
  pollLogin: vi.fn(),
  cancelLogin: vi.fn(),
}));

vi.mock("@/lib/harnessLogins", async (importOriginal) => {
  const actual = await importOriginal<typeof HarnessLoginsModule>();
  return {
    ...actual,
    fetchHarnessLoginStatus: async (cli: string) => api.statuses[cli] ?? null,
    connectHarnessLogin: api.connect,
    disconnectHarnessLogin: api.disconnect,
    startHarnessLogin: api.startLogin,
    submitHarnessLoginCode: api.submitCode,
    pollHarnessLogin: api.pollLogin,
    cancelHarnessLogin: api.cancelLogin,
  };
});

function status(overrides: Record<string, unknown> = {}) {
  return {
    enabled: true,
    connected: false,
    connected_at: null,
    provider: "codex",
    provider_names: ["codex-enterprise"],
    restricted: true,
    status: null,
    connection_status: null,
    status_reason: null,
    expires_at: null,
    tenant: {},
    broker_available: false,
    broker_flow: null,
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  api.statuses = {};
  api.connect.mockReset();
  api.disconnect.mockReset();
  api.startLogin.mockReset();
  api.submitCode.mockReset();
  api.pollLogin.mockReset();
  api.cancelLogin.mockReset();
});

describe("HarnessLoginsSettingsGroup", () => {
  it("shows all four cards, hides unconfigured providers", async () => {
    api.statuses = { codex: status(), claude: status(), antigravity: status() };
    render(<HarnessLoginsSettingsGroup />);
    expect(await screen.findByTestId("harness-login-codex")).toBeTruthy();
    expect(screen.getByTestId("harness-login-claude")).toBeTruthy();
    expect(screen.getByTestId("harness-login-antigravity")).toBeTruthy();
    await waitFor(() => expect(screen.queryByTestId("harness-login-copilot")).toBeNull());
    expect(screen.getAllByText("Not connected")).toHaveLength(3);
  });

  it("connects codex with a pasted token and flips to connected", async () => {
    api.statuses = { codex: status() };
    api.connect.mockImplementation(async () => {
      api.statuses.codex = status({ connected: true, tenant: { workspace_id: "ws-example" } });
    });
    render(<HarnessLoginsSettingsGroup />);
    const input = await screen.findByTestId("harness-login-codex-access_token");
    fireEvent.change(input, { target: { value: "token-123" } });
    fireEvent.click(screen.getByTestId("harness-login-codex-connect"));
    expect(await screen.findByText(/Connected/)).toBeTruthy();
    expect(api.connect).toHaveBeenCalledWith("codex", { access_token: "token-123" });
    expect(screen.getByTestId("harness-login-codex-disconnect")).toBeTruthy();
  });

  it("surfaces enterprise allowlist rejection as an error", async () => {
    api.statuses = { claude: status() };
    api.connect.mockRejectedValue(
      new Error("Claude login is a personal plan; enterprise-only allowlist is configured"),
    );
    render(<HarnessLoginsSettingsGroup />);
    const input = await screen.findByTestId("harness-login-claude-access_token");
    expect((input as HTMLInputElement).type).toBe("password");
    fireEvent.change(input, { target: { value: "claude-access" } });
    fireEvent.change(screen.getByTestId("harness-login-claude-refresh_token"), {
      target: { value: "claude-refresh" },
    });
    fireEvent.change(screen.getByTestId("harness-login-claude-subscription_type"), {
      target: { value: "max" },
    });
    fireEvent.click(screen.getByTestId("harness-login-claude-connect"));
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toContain("personal plan");
    // Only the necessary flat fields are submitted — no JSON blob.
    expect(api.connect).toHaveBeenCalledWith("claude", {
      access_token: "claude-access",
      refresh_token: "claude-refresh",
      subscription_type: "max",
    });
  });

  it("accepts expiry pasted as epoch-ms / ISO text, rejects garbage", async () => {
    api.statuses = { claude: status() };
    api.connect.mockResolvedValue(undefined);
    render(<HarnessLoginsSettingsGroup />);
    const expiry = await screen.findByTestId("harness-login-claude-expires_at");
    expect((expiry as HTMLInputElement).type).toBe("text");
    fireEvent.change(screen.getByTestId("harness-login-claude-access_token"), {
      target: { value: "claude-access" },
    });
    // Claude expiresAt pasted as-is: epoch milliseconds.
    fireEvent.change(expiry, { target: { value: "1797584400000" } });
    fireEvent.click(screen.getByTestId("harness-login-claude-connect"));
    await waitFor(() =>
      expect(api.connect).toHaveBeenCalledWith("claude", {
        access_token: "claude-access",
        expires_at: 1797584400,
      }),
    );
    // ISO text parses too; garbage shows an inline error and blocks submit.
    expect(parsePastedExpiry("2026-12-18T09:00:00Z")).toBe(1797584400);
    expect(parsePastedExpiry("2026-12-18 09:00:00")).not.toBeNull();
    expect(parsePastedExpiry("next Tuesday-ish")).toBeNull();
  });

  it("shows expiring and revoked states from connection_status", async () => {
    api.statuses = {
      claude: status({
        connected: true,
        status: "connected",
        connection_status: "expiring",
        expires_at: Date.now() / 1000 + 600,
      }),
      copilot: status({
        connected: true,
        status: "revoked",
        connection_status: "revoked",
        status_reason: "revoked",
      }),
    };
    render(<HarnessLoginsSettingsGroup />);
    expect(await screen.findByText(/Expiring soon/)).toBeTruthy();
    expect(screen.getByText(/Revoked — reconnect/)).toBeTruthy();
    expect(screen.getByTestId("harness-login-claude-connect")).toBeTruthy();
    expect(screen.getByTestId("harness-login-copilot-connect")).toBeTruthy();
  });

  it("shows needs-relogin for an expired connection and disconnects", async () => {
    api.statuses = {
      antigravity: status({
        connected: true,
        connection_status: "needs_relogin",
        expires_at: Date.now() / 1000 - 60,
      }),
    };
    api.disconnect.mockImplementation(async () => {
      api.statuses.antigravity = status();
    });
    render(<HarnessLoginsSettingsGroup />);
    expect(await screen.findByText("Needs relogin")).toBeTruthy();
    fireEvent.click(screen.getByTestId("harness-login-antigravity-disconnect"));
    await waitFor(() => expect(api.disconnect).toHaveBeenCalledWith("antigravity"));
    expect(await screen.findByText("Not connected")).toBeTruthy();
  });

  it("drives the broker paste-code flow and flips to connected", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      api.statuses = {
        claude: status({ provider: "claude", broker_available: true, broker_flow: "paste_code" }),
      };
      const attempt = (state: string) => ({
        attempt_id: "attempt-1",
        cli: "claude",
        flow: "paste_code",
        state,
        verification_url:
          state === "awaiting_code" ? "https://claude.ai/oauth/authorize?x=1" : null,
        user_code: null,
        expires_at: Date.now() / 1000 + 300,
        error: null,
      });
      api.startLogin.mockResolvedValue(attempt("awaiting_code"));
      api.submitCode.mockResolvedValue(attempt("completing"));
      api.pollLogin.mockImplementation(async () => {
        api.statuses.claude = status({
          provider: "claude",
          connected: true,
          tenant: { organization_id: "org-example" },
          broker_available: true,
          broker_flow: "paste_code",
        });
        return { ...attempt("completed"), connected: true };
      });
      render(<HarnessLoginsSettingsGroup />);
      // Sign-in is primary; manual paste is collapsed behind a disclosure.
      expect(await screen.findByTestId("harness-login-claude-signin")).toBeTruthy();
      expect(screen.getByText(/paste the authorization code/)).toBeTruthy();
      expect(screen.queryByTestId("harness-login-claude-access_token")).toBeNull();
      expect(screen.queryByTestId("harness-login-claude-broker-hint")).toBeNull();
      fireEvent.click(screen.getByTestId("harness-login-claude-signin"));
      expect(await screen.findByTestId("harness-login-claude-url")).toBeTruthy();
      expect(screen.getByText(/never one anyone sent you/)).toBeTruthy();
      fireEvent.change(screen.getByTestId("harness-login-claude-code-input"), {
        target: { value: "auth-code-1" },
      });
      fireEvent.click(screen.getByTestId("harness-login-claude-code-submit"));
      await vi.advanceTimersByTimeAsync(2100);
      expect(await screen.findByText(/Connected/)).toBeTruthy();
      expect(api.submitCode).toHaveBeenCalledWith("claude", "attempt-1", "auth-code-1");
    } finally {
      vi.useRealTimers();
    }
  });

  it("expands manual paste fields from the disclosure when broker is available", async () => {
    api.statuses = {
      codex: status({ broker_available: true, broker_flow: "device" }),
    };
    render(<HarnessLoginsSettingsGroup />);
    const toggle = await screen.findByTestId("harness-login-codex-manual-toggle");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByTestId("harness-login-codex-access_token")).toBeNull();
    // Device flow copy: nothing to paste back.
    expect(screen.getByText(/nothing to paste back/)).toBeTruthy();
    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByTestId("harness-login-codex-access_token")).toBeTruthy();
    fireEvent.click(toggle);
    expect(screen.queryByTestId("harness-login-codex-access_token")).toBeNull();
  });

  it("shows manual fields plus operator hint when broker is unavailable", async () => {
    api.statuses = { copilot: status({ provider: "copilot" }) };
    render(<HarnessLoginsSettingsGroup />);
    expect(await screen.findByTestId("harness-login-copilot-access_token")).toBeTruthy();
    expect(screen.queryByTestId("harness-login-copilot-signin")).toBeNull();
    expect(screen.queryByTestId("harness-login-copilot-manual-toggle")).toBeNull();
    const hint = screen.getByTestId("harness-login-copilot-broker-hint");
    expect(hint.textContent).toContain("OMNIGENT_HARNESS_LOGIN_BROKER");
  });

  it("device flow shows prominent code with copy button and cancel works", async () => {
    api.statuses = {
      codex: status({ broker_available: true, broker_flow: "device" }),
    };
    api.startLogin.mockResolvedValue({
      attempt_id: "attempt-2",
      cli: "codex",
      flow: "device",
      state: "awaiting_device",
      verification_url: "https://auth.openai.com/device",
      user_code: "ABCD-1234",
      expires_at: Date.now() / 1000 + 300,
      error: null,
    });
    api.cancelLogin.mockResolvedValue(undefined);
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    render(<HarnessLoginsSettingsGroup />);
    fireEvent.click(await screen.findByTestId("harness-login-codex-signin"));
    expect(await screen.findByTestId("harness-login-codex-user-code")).toBeTruthy();
    expect(screen.getByTestId("harness-login-codex-user-code").textContent).toBe("ABCD-1234");
    const url = screen.getByTestId("harness-login-codex-url");
    expect(url.getAttribute("href")).toBe("https://auth.openai.com/device");
    expect(url.getAttribute("target")).toBe("_blank");
    expect(screen.getByText(/Waiting for sign-in to complete/)).toBeTruthy();
    fireEvent.click(screen.getByTestId("harness-login-codex-copy-code"));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("ABCD-1234"));
    expect(await screen.findByText("Copied")).toBeTruthy();
    fireEvent.click(screen.getByTestId("harness-login-codex-cancel"));
    await waitFor(() => expect(api.cancelLogin).toHaveBeenCalledWith("codex", "attempt-2"));
    await waitFor(() => expect(screen.queryByTestId("harness-login-codex-attempt")).toBeNull());
    expect(screen.getByTestId("harness-login-codex-signin")).toBeTruthy();
  });

  it("surfaces a failed sign-in attempt (allowlist mismatch) as an error", async () => {
    api.statuses = {
      claude: status({ provider: "claude", broker_available: true, broker_flow: "paste_code" }),
    };
    api.startLogin.mockResolvedValue({
      attempt_id: "attempt-3",
      cli: "claude",
      flow: "paste_code",
      state: "failed",
      verification_url: null,
      user_code: null,
      expires_at: Date.now() / 1000 + 300,
      error: "signed-in account is not in the enterprise allowlist",
    });
    render(<HarnessLoginsSettingsGroup />);
    fireEvent.click(await screen.findByTestId("harness-login-claude-signin"));
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toContain("enterprise allowlist");
    expect(screen.queryByTestId("harness-login-claude-attempt")).toBeNull();
  });
});
