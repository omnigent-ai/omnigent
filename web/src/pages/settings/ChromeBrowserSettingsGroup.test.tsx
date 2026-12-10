// Guards the Chrome browser group in Settings: a host's own profile setup, read, edited and saved.
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type * as HostsModule from "@/hooks/useHosts";
import { settingsRouteTable } from "@/test/settingsPageRoutes";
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
  ] as { host_id: string; name: string; status: string; sandbox_provider?: string }[],
}));

// The real sandbox filtering, so a link to a sandbox host is checked as Settings sees it.
vi.mock("@/hooks/useHosts", async (importOriginal) => {
  const actual = await importOriginal<typeof HostsModule>();
  return {
    ...actual,
    useHosts: (options: { sourceHostId?: string | null } = {}) => ({
      data: actual.withoutSandboxHosts(hosts.list as HostsModule.Host[], options.sourceHostId),
      isPending: false,
    }),
  };
});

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
  // The group's switch reads the picked host; its own tests are in ChromeBrowserHostChromeSetting.
  vi.stubGlobal(
    "fetch",
    settingsRouteTable([
      {
        url: "/v1/hosts/h1/chrome_browser/host_chrome",
        body: { status: "ok", enabled: false, saved: false },
      },
    ]).fetch,
  );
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
      environment: null,
      saved: SAVED,
    });
    vi.mocked(saveHostProfileSetup).mockImplementation(async (_host, setting) => ({
      status: "ok",
      deployment: null,
      environment: null,
      saved: setting,
    }));
    const user = userEvent.setup();
    renderGroup();

    const done = await screen.findByRole("textbox", { name: "Signed in when this page loads" });
    expect(getHostProfileSetup).toHaveBeenCalledWith("h1");
    expect(screen.getByRole("textbox", { name: "Sign-in start page" })).toHaveValue(
      "https://sso.example.com/start",
    );
    // A field without a `*_match` mode defaults to regex.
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
      first_setup_match: "regex",
    });
    expect(
      await screen.findByText("Saved. Sessions started from now on use it."),
    ).toBeInTheDocument();
  });

  it("shows a deployment's setup read-only, without Save", async () => {
    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: {
        setup_start_url: "https://sso.example.com/deployment",
        copy_sign_in_domains: ["example.com"],
      },
      environment: null,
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
      environment: null,
      saved: SAVED,
    });
    vi.mocked(saveHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: null,
      environment: null,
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
    // The first-sign-in addresses are a field of their own, so clearing them is visible too.
    await user.clear(
      screen.getByRole("textbox", { name: "Needs sign-in until the first sign-in" }),
    );
    await user.click(screen.getByRole("button", { name: "Save profile setup" }));

    expect(saveHostProfileSetup).toHaveBeenCalledWith("h1", null);
    expect(await screen.findByText(/^Removed\./)).toBeInTheDocument();
  });

  it("says why a host's setup can't be read or saved", async () => {
    vi.mocked(getHostProfileSetup).mockResolvedValueOnce({
      status: "not_supported",
      deployment: null,
      environment: null,
      saved: null,
      error: "This host is too old to save a profile setup setting. Update it.",
    });
    const { unmount } = renderGroup();
    expect(await screen.findByRole("alert")).toHaveTextContent("too old to save a profile setup");
    unmount();

    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: null,
      environment: null,
      saved: null,
    });
    vi.mocked(saveHostProfileSetup).mockResolvedValue({
      status: "invalid",
      deployment: null,
      environment: null,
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

  it("shows and saves the first-sign-in addresses with their own regex box", async () => {
    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: null,
      environment: null,
      saved: SAVED,
    });
    vi.mocked(saveHostProfileSetup).mockImplementation(async (_host, setting) => ({
      status: "ok",
      deployment: null,
      environment: null,
      saved: setting,
    }));
    const user = userEvent.setup();
    renderGroup();

    const first = await screen.findByRole("textbox", {
      name: "Needs sign-in until the first sign-in",
    });
    expect(first).toHaveValue("https://idp\\.example\\.com/.*");
    const firstRegex = screen.getByRole("checkbox", {
      name: "Needs sign-in until the first sign-in addresses are regular expressions",
    });
    expect(firstRegex).toBeChecked();

    await user.clear(first);
    await user.type(first, "https://idp.example.com/");
    await user.click(firstRegex);
    await user.click(screen.getByRole("button", { name: "Save profile setup" }));

    expect(vi.mocked(saveHostProfileSetup).mock.calls[0][1]).toMatchObject({
      first_setup_patterns: ["https://idp.example.com/"],
      first_setup_match: "prefix",
    });
  });

  it("starts from the host's environment value and keeps its first-sign-in rules", async () => {
    const environment = {
      setup_start_url: "https://sso.example.com/env",
      first_setup_patterns: ["https://idp\\.example\\.com/.*"],
    };
    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: null,
      saved: null,
      environment,
    });
    vi.mocked(saveHostProfileSetup)
      .mockImplementationOnce(async (_host, setting) => ({
        status: "ok",
        deployment: null,
        saved: setting,
        environment,
      }))
      .mockResolvedValue({ status: "ok", deployment: null, saved: null, environment });
    const user = userEvent.setup();
    renderGroup();

    expect(await screen.findByText(/From this host's environment/)).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Sign-in start page" })).toHaveValue(
      "https://sso.example.com/env",
    );
    await user.type(
      screen.getByRole("textbox", { name: "Needs sign-in" }),
      "https://sso.example.com/signin",
    );
    await user.click(screen.getByRole("button", { name: "Save profile setup" }));

    expect(vi.mocked(saveHostProfileSetup).mock.calls[0][1]).toMatchObject({
      setup_start_url: "https://sso.example.com/env",
      first_setup_patterns: ["https://idp\\.example\\.com/.*"],
      needs_setup_patterns: ["https://sso.example.com/signin"],
    });
    expect(
      await screen.findByText("Saved. Sessions started from now on use it."),
    ).toBeInTheDocument();

    // Removing the saved value falls back to the environment's, and says so.
    await user.clear(screen.getByRole("textbox", { name: "Sign-in start page" }));
    await user.clear(screen.getByRole("textbox", { name: "Needs sign-in" }));
    await user.clear(
      screen.getByRole("textbox", { name: "Needs sign-in until the first sign-in" }),
    );
    await user.click(screen.getByRole("button", { name: "Save profile setup" }));
    expect(
      await screen.findByText(
        "Removed. Sessions started from now on use this host's environment value.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Sign-in start page" })).toHaveValue(
      "https://sso.example.com/env",
    );
  });

  it("clears an error once a field changes, and locks the fields while saving", async () => {
    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: null,
      saved: null,
      environment: null,
    });
    let answer: (value: Awaited<ReturnType<typeof saveHostProfileSetup>>) => void = () => {};
    vi.mocked(saveHostProfileSetup).mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const user = userEvent.setup();
    renderGroup();
    const needs = await screen.findByRole("textbox", { name: "Needs sign-in" });

    await user.type(needs, "https://sso.example.com/signin");
    await user.click(screen.getByRole("button", { name: "Save profile setup" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Add a sign-in start page");
    const start = screen.getByRole("textbox", { name: "Sign-in start page" });
    await user.type(start, "https://sso.example.com/");
    expect(screen.queryByRole("alert")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Save profile setup" }));
    expect(start).toHaveAttribute("readonly");
    answer({ status: "ok", deployment: null, saved: null, environment: null });
    await waitFor(() => expect(start).not.toHaveAttribute("readonly"));
  });

  it("keeps the picked host and its edits when it goes offline", async () => {
    hosts.list = [
      { host_id: "h1", name: "laptop", status: "online" },
      { host_id: "h3", name: "desktop", status: "online" },
    ];
    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: null,
      saved: null,
      environment: null,
    });
    const user = userEvent.setup();
    const { rerender } = renderGroup();
    const start = await screen.findByRole("textbox", { name: "Sign-in start page" });
    await user.type(start, "https://sso.example.com/");

    hosts.list = [
      { host_id: "h1", name: "laptop", status: "offline" },
      { host_id: "h3", name: "desktop", status: "online" },
    ];
    rerender(
      <MemoryRouter>
        <ChromeBrowserSettingsGroup />
      </MemoryRouter>,
    );

    expect(screen.getByText(/This host went offline/)).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Sign-in start page" })).toHaveValue(
      "https://sso.example.com/",
    );
    expect(screen.getByRole("button", { name: "Save profile setup" })).toBeDisabled();
    expect(getHostProfileSetup).toHaveBeenCalledTimes(1);
    expect(getHostProfileSetup).not.toHaveBeenCalledWith("h3");
  });

  it("offers only online hosts, and says to connect one when none is", async () => {
    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: null,
      saved: null,
      environment: null,
    });
    const user = userEvent.setup();
    const { unmount } = renderGroup();
    await user.click(await screen.findByRole("combobox", { name: "Machine" }));
    expect(screen.getByRole("option", { name: "laptop" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "build-box" })).toBeNull();
    unmount();
    vi.mocked(getHostProfileSetup).mockClear();

    hosts.list = [{ host_id: "h2", name: "build-box", status: "offline" }];
    renderGroup();

    expect(screen.getByText("Connect a host to change its profile setup.")).toBeInTheDocument();
    expect(getHostProfileSetup).not.toHaveBeenCalled();
  });
});

describe("copy sign-in sites", () => {
  it("saves sites to copy, with or without a sign-in start page", async () => {
    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: null,
      environment: null,
      saved: null,
    });
    vi.mocked(saveHostProfileSetup).mockImplementation(async (_host, setting) => ({
      status: "ok",
      deployment: null,
      environment: null,
      saved: setting,
    }));
    const user = userEvent.setup();
    renderGroup();

    const sites = await screen.findByRole("textbox", { name: "Sites to copy from your Chrome" });
    await user.type(sites, "example.com\n\ndocs.example.org\n");
    await user.click(screen.getByRole("button", { name: "Save profile setup" }));

    expect(saveHostProfileSetup).toHaveBeenCalledWith("h1", {
      setup_done_pattern: null,
      setup_done_match: "prefix",
      needs_setup_patterns: [],
      needs_setup_match: "prefix",
      first_setup_patterns: [],
      first_setup_match: "prefix",
      copy_sign_in_domains: ["example.com", "docs.example.org"],
    });
    expect(sites).toHaveValue("example.com\ndocs.example.org");

    // Sign-in fields still need a start page.
    await user.type(screen.getByRole("textbox", { name: "Needs sign-in" }), "https://a.example/");
    await user.click(screen.getByRole("button", { name: "Save profile setup" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Add a sign-in start page");
  });
});

describe("a deployment setting that covers one part", () => {
  it("keeps the host's own sign-in fields editable under deployment sites", async () => {
    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: { copy_sign_in_domains: ["deployment.example"] },
      environment: null,
      saved: { ...SAVED, copy_sign_in_domains: ["saved.example"] },
    });
    vi.mocked(saveHostProfileSetup).mockImplementation(async (_host, setting) => ({
      status: "ok",
      deployment: { copy_sign_in_domains: ["deployment.example"] },
      environment: null,
      saved: setting,
    }));
    const user = userEvent.setup();
    renderGroup();

    const start = await screen.findByRole("textbox", { name: "Sign-in start page" });
    // The host still applies its own sign-in fields, so they show and can change.
    expect(start).toHaveValue("https://sso.example.com/start");
    expect(start).not.toHaveAttribute("readonly");
    const sites = screen.getByRole("textbox", { name: "Sites to copy from your Chrome" });
    expect(sites).toHaveValue("deployment.example");
    expect(sites).toHaveAttribute("readonly");
    expect(screen.getByText(/The sites to copy are set by your deployment/)).toBeInTheDocument();

    await user.clear(start);
    await user.type(start, "https://sso.example.com/new");
    await user.click(screen.getByRole("button", { name: "Save profile setup" }));

    // The saved sites stay as they were; only the editable part changes.
    expect(saveHostProfileSetup).toHaveBeenCalledWith(
      "h1",
      expect.objectContaining({
        setup_start_url: "https://sso.example.com/new",
        copy_sign_in_domains: ["saved.example"],
      }),
    );
    expect(
      await screen.findByRole("textbox", { name: "Sites to copy from your Chrome" }),
    ).toHaveValue("deployment.example");
  });

  it("keeps the host's own sites editable under a deployment sign-in setup", async () => {
    vi.mocked(getHostProfileSetup).mockResolvedValue({
      status: "ok",
      deployment: { setup_start_url: "https://sso.example.com/deployment" },
      environment: null,
      saved: SAVED,
    });
    renderGroup();

    const start = await screen.findByRole("textbox", { name: "Sign-in start page" });
    expect(start).toHaveValue("https://sso.example.com/deployment");
    expect(start).toHaveAttribute("readonly");
    expect(
      screen.getByRole("textbox", { name: "Sites to copy from your Chrome" }),
    ).not.toHaveAttribute("readonly");
    expect(screen.getByRole("button", { name: "Save profile setup" })).toBeInTheDocument();
  });
});

describe("profile setup form conversion", () => {
  it("keeps fields it doesn't edit and treats an empty form as no setup", () => {
    const form = formFromSetting(SAVED);
    expect(settingFromForm(form, { ...SAVED, future_key: 1 })).toEqual({
      ...SAVED,
      future_key: 1,
      setup_done_match: "regex",
      first_setup_match: "regex",
    });
    expect(settingFromForm(formFromSetting(null), null)).toBeNull();
    const withSites = { ...SAVED, copy_sign_in_domains: ["example.com"] };
    expect(formFromSetting(withSites).copyDomains).toBe("example.com");
    // Clearing the sites keeps the key, emptied, so the saved list goes away.
    expect(
      settingFromForm({ ...formFromSetting(withSites), copyDomains: "" }, withSites),
    ).toMatchObject({ copy_sign_in_domains: [] });
  });
});
