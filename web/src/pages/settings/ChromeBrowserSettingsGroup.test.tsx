import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  ChromeBrowserSettingsGroup,
  formFromSetting,
  settingFromForm,
} from "./ChromeBrowserSettingsGroup";
import { getHostProfileSetup, saveHostProfileSetup } from "./chromeBrowserProfileSetupApi";

vi.mock("./chromeBrowserProfileSetupApi", () => ({
  getHostProfileSetup: vi.fn(),
  saveHostProfileSetup: vi.fn(),
}));

const hosts = vi.hoisted(() => ({
  list: [
    { host_id: "h1", name: "laptop", status: "online" },
    { host_id: "h2", name: "build-box", status: "offline" },
  ] as { host_id: string; name: string; status: string }[],
}));

vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: hosts.list, isPending: false }),
}));

function renderGroup() {
  return render(
    <MemoryRouter>
      <ChromeBrowserSettingsGroup />
    </MemoryRouter>,
  );
}

const SAVED = {
  setup_start_url: "https://sso.example.com/start",
  setup_done_pattern: "https://app\\.example\\.com/home.*",
  needs_setup_patterns: ["https://sso.example.com/signin"],
  needs_setup_match: "prefix" as const,
  first_setup_patterns: ["https://idp\\.example\\.com/.*"],
};

beforeEach(() => {
  vi.mocked(getHostProfileSetup).mockReset();
  vi.mocked(saveHostProfileSetup).mockReset();
  hosts.list = [
    { host_id: "h1", name: "laptop", status: "online" },
    { host_id: "h2", name: "build-box", status: "offline" },
  ];
});

describe("ChromeBrowserSettingsGroup", () => {
  it("shows the host's saved setup and saves plain addresses as prefixes", async () => {
    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: null,
      saved: SAVED,
    });
    vi.mocked(saveHostProfileSetup).mockImplementation(async (_host, setting) => ({
      status: "ok",
      deployment: null,
      saved: setting,
    }));
    const user = userEvent.setup();
    renderGroup();

    const done = await screen.findByRole("textbox", { name: "Signed in when this page loads" });
    expect(getHostProfileSetup).toHaveBeenCalledWith("h1");
    expect(screen.getByRole("textbox", { name: "Sign-in start page" })).toHaveValue(
      "https://sso.example.com/start",
    );
    // A field saved without a match mode is a regex, as the setting's JSON has always been.
    expect(
      screen.getByRole("checkbox", { name: "Signed-in page is a regular expression" }),
    ).toBeChecked();
    expect(
      screen.getByRole("checkbox", { name: "Needs sign-in addresses are regular expressions" }),
    ).not.toBeChecked();

    await user.clear(done);
    await user.type(done, "https://app.example.com/home");
    await user.click(
      screen.getByRole("checkbox", { name: "Signed-in page is a regular expression" }),
    );
    await user.type(
      screen.getByRole("textbox", { name: "Needs sign-in" }),
      "\nhttps://sso.example.com/mfa\n",
    );
    await user.click(screen.getByRole("button", { name: "Save profile setup" }));

    expect(saveHostProfileSetup).toHaveBeenCalledWith("h1", {
      ...SAVED,
      setup_done_pattern: "https://app.example.com/home",
      setup_done_match: "prefix",
      needs_setup_patterns: ["https://sso.example.com/signin", "https://sso.example.com/mfa"],
      needs_setup_match: "prefix",
    });
    expect(
      await screen.findByText("Saved. Sessions started from now on use it."),
    ).toBeInTheDocument();
  });

  it("shows a deployment's setup read-only, without Save", async () => {
    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: { setup_start_url: "https://sso.example.com/deployment" },
      saved: SAVED,
    });
    renderGroup();

    const start = await screen.findByRole("textbox", { name: "Sign-in start page" });
    expect(start).toHaveValue("https://sso.example.com/deployment");
    expect(start).toHaveAttribute("readonly");
    expect(screen.getByText(/Set by your deployment/)).toBeInTheDocument();
    expect(
      screen.getByRole("checkbox", { name: "Signed-in page is a regular expression" }),
    ).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Save profile setup" })).toBeNull();
  });

  it("asks for a start page, and removes the setup when every field is cleared", async () => {
    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: null,
      saved: SAVED,
    });
    vi.mocked(saveHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: null,
      saved: null,
    });
    const user = userEvent.setup();
    renderGroup();
    const start = await screen.findByRole("textbox", { name: "Sign-in start page" });

    await user.clear(start);
    await user.click(screen.getByRole("button", { name: "Save profile setup" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Add a sign-in start page");
    expect(saveHostProfileSetup).not.toHaveBeenCalled();

    await user.clear(screen.getByRole("textbox", { name: "Signed in when this page loads" }));
    await user.clear(screen.getByRole("textbox", { name: "Needs sign-in" }));
    await user.click(screen.getByRole("button", { name: "Save profile setup" }));

    expect(saveHostProfileSetup).toHaveBeenCalledWith("h1", null);
    expect(await screen.findByText(/^Removed\./)).toBeInTheDocument();
  });

  it("says why a host's setup can't be read or saved", async () => {
    vi.mocked(getHostProfileSetup).mockResolvedValueOnce({
      status: "not_supported",
      deployment: null,
      saved: null,
      error: "This host is too old to save a profile setup setting. Update it.",
    });
    const { unmount } = renderGroup();
    expect(await screen.findByRole("alert")).toHaveTextContent("too old to save a profile setup");
    unmount();

    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: null,
      saved: null,
    });
    vi.mocked(saveHostProfileSetup).mockResolvedValue({
      status: "invalid",
      deployment: null,
      saved: null,
      error: "setup_done_pattern: setup_done_pattern isn't a valid regular expression",
    });
    const user = userEvent.setup();
    renderGroup();
    await user.type(
      await screen.findByRole("textbox", { name: "Sign-in start page" }),
      "https://sso.example.com/",
    );
    await user.click(screen.getByRole("button", { name: "Save profile setup" }));
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("isn't a valid regular expression"),
    );
  });

  it("offers only online hosts, and says to connect one when none is", async () => {
    hosts.list = [{ host_id: "h2", name: "build-box", status: "offline" }];
    renderGroup();

    expect(screen.getByText("Connect a host to change its profile setup.")).toBeInTheDocument();
    expect(getHostProfileSetup).not.toHaveBeenCalled();
  });
});

describe("profile setup form conversion", () => {
  it("keeps fields it doesn't edit and treats an empty form as no setup", () => {
    const form = formFromSetting(SAVED);
    expect(settingFromForm(form, SAVED)).toEqual({ ...SAVED, setup_done_match: "regex" });
    expect(settingFromForm(formFromSetting(null), null)).toBeNull();
  });
});
