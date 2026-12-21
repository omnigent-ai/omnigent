import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { HarnessLoginsSettingsGroup } from "./HarnessLoginsSettingsGroup";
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
});
