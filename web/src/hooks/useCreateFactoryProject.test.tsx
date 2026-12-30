// useCreateFactoryProject: launch-setting rules, the create → opt-in → Lead sequence,
// partial-failure recovery, and settling creates that are replaced or unmounted.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AUTO_HARNESS_ID } from "@/lib/agentLabels";
import type * as CapabilitiesModule from "@/lib/CapabilitiesContext";
import { factoryKeys, LEAD_IDENTITY_ID } from "@/lib/factoryApi";
import type * as FactoryApiModule from "@/lib/factoryApi";
import type * as ProjectsApiModule from "@/lib/projectsApi";

import {
  type CreatedFactoryProject,
  type FactoryProjectLaunchSettings,
  factoryProjectConfig,
  FactoryProjectSettingsError,
  FactoryRuntimeConfigError,
  FactorySetupError,
  useCreateFactoryProject,
} from "./useCreateFactoryProject";

const mocks = vi.hoisted(() => ({
  createProject: vi.fn(),
  setFactoryEnabled: vi.fn(),
  startIdentitySession: vi.fn(),
  serverInfo: {} as unknown,
}));

vi.mock("@/lib/CapabilitiesContext", async (importOriginal) => ({
  ...(await importOriginal<typeof CapabilitiesModule>()),
  useServerInfo: () => mocks.serverInfo,
}));

vi.mock("@/lib/projectsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ProjectsApiModule>()),
  createProject: mocks.createProject,
}));

vi.mock("@/lib/factoryApi", async (importOriginal) => ({
  ...(await importOriginal<typeof FactoryApiModule>()),
  setFactoryEnabled: mocks.setFactoryEnabled,
  startIdentitySession: mocks.startIdentitySession,
}));

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
// Some deployments issue numeric session ids rather than 32 hex.
const LEAD_SESSION_ID = "9007199254740993";
const placement = { host_id: "host_1", workspace: "/work/garden" };
const launch = {
  agentId: "agent_claude",
  harness: "native-claude",
  model: "opus",
  effort: "high",
  permissionMode: "plan",
};

function serverInfo(projectModes = true) {
  return {
    features: { factory: true },
    factory_project_runtime_validation: true,
    factory_project_permission_modes: projectModes,
  };
}

/** Lets every queued promise continuation run. */
const flush = () =>
  new Promise((resolve) => {
    setTimeout(resolve, 0);
  });

function renderCreate() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, ...renderHook(() => useCreateFactoryProject(), { wrapper }) };
}

beforeEach(() => {
  mocks.serverInfo = serverInfo();
  mocks.createProject
    .mockReset()
    .mockImplementation(async (name: string, config?: Record<string, unknown>) => ({
      id: PROJECT_ID,
      name,
      config: config ?? {},
    }));
  mocks.setFactoryEnabled.mockReset().mockResolvedValue({ enabled: true });
  mocks.startIdentitySession.mockReset().mockResolvedValue({
    identity_id: LEAD_IDENTITY_ID,
    session_id: LEAD_SESSION_ID,
    created: true,
  });
});

describe("useCreateFactoryProject", () => {
  it("creates from a preview once without a separate opt-in or a plain project fallback", async () => {
    const template = { body: "version: 1", revision: "preview" };
    const input = { name: "Imported", config: placement, template };
    const { result, rerender } = renderCreate();
    await expect(result.current.create(input)).rejects.toThrow("Template import is unavailable");
    expect(mocks.createProject).not.toHaveBeenCalled();
    mocks.serverInfo = {
      ...serverInfo(),
      features: { factory: true, factory_config_templates: true },
    };
    rerender();
    await act(async () => {
      await result.current.create(input);
    });
    expect(mocks.createProject).toHaveBeenCalledExactlyOnceWith(
      "Imported",
      placement,
      true,
      expect.objectContaining({ template }),
    );
    expect(mocks.setFactoryEnabled).not.toHaveBeenCalled();
    expect(mocks.startIdentitySession).toHaveBeenCalledOnce();
  });

  it("saves the launch settings with the agent's harness, then starts the Lead", async () => {
    const steps: string[] = [];
    const { result } = renderCreate();
    let created: CreatedFactoryProject | null = null;
    await act(async () => {
      created = await result.current.create(
        { name: "Garden", config: placement, launch },
        {
          onCreated: (_project, factory) => steps.push(`created:${factory}`),
          onProgress: (step) => steps.push(step),
        },
      );
    });

    expect(mocks.createProject).toHaveBeenCalledExactlyOnceWith(
      "Garden",
      {
        ...placement,
        agent_id: "agent_claude",
        harness: "claude-native",
        model: "opus",
        effort: "high",
        permission_mode: "plan",
      },
      true,
      { retryRateLimited: true },
    );
    expect(mocks.setFactoryEnabled).toHaveBeenCalledExactlyOnceWith(PROJECT_ID, true);
    expect(mocks.startIdentitySession).toHaveBeenCalledExactlyOnceWith(
      PROJECT_ID,
      LEAD_IDENTITY_ID,
    );
    expect(created).toEqual({
      project: expect.objectContaining({ id: PROJECT_ID }),
      factory: true,
      leadSessionId: LEAD_SESSION_ID,
    });
    expect(steps).toEqual(["creating-project", "created:true", "starting-lead"]);
  });

  it("saves no harness without a permission mode", () => {
    expect(
      factoryProjectConfig(placement, {
        agentId: "agent_codex",
        harness: "codex-native",
        model: " m ",
      }),
    ).toEqual({ ...placement, agent_id: "agent_codex", model: "m" });
  });

  it.each<[string, FactoryProjectLaunchSettings, Readonly<Record<string, string>>?]>([
    [
      "a mode that skips approval",
      { harness: "claude-native", permissionMode: "bypassPermissions" },
    ],
    [
      "a mode the harness doesn't offer roles",
      { harness: "claude-native", permissionMode: "read-only" },
    ],
    ["a mode with Smart Routing", { harness: AUTO_HARNESS_ID, permissionMode: "default" }],
    ["a mode without a harness", { permissionMode: "default" }],
    [
      "Pi Ask while the declaration loads",
      { harness: "pi-native", permissionMode: "ask" },
      undefined,
    ],
    ["Pi Ask without a server declaration", { harness: "pi-native", permissionMode: "ask" }, {}],
  ])("refuses %s", (_case, settings, roleModes) => {
    expect(() => factoryProjectConfig(placement, settings, roleModes)).toThrow(
      FactoryProjectSettingsError,
    );
  });

  it.each([
    ["a mode that skips approval", { ...launch, permissionMode: "bypassPermissions" }, true],
    ["a mode the server can't save", launch, false],
  ])("refuses %s before any request", async (_case, settings, projectModes) => {
    mocks.serverInfo = serverInfo(projectModes);
    const { result } = renderCreate();
    await expect(
      result.current.create({ name: "Garden", config: placement, launch: settings }),
    ).rejects.toBeInstanceOf(FactoryProjectSettingsError);
    expect(mocks.createProject).not.toHaveBeenCalled();
  });

  it("refuses a Factory project with no host before any request", async () => {
    const { result } = renderCreate();
    const refused = result.current.create({ name: "Garden", launch });
    await expect(refused).rejects.toBeInstanceOf(FactoryRuntimeConfigError);
    await expect(refused).rejects.toMatchObject({ issue: { code: "host" } });
    expect(mocks.createProject).not.toHaveBeenCalled();
  });

  it("returns the project with Factory on when the Lead can't start", async () => {
    mocks.startIdentitySession.mockRejectedValue(new Error("No host is connected."));
    const { client, result } = renderCreate();
    let created: CreatedFactoryProject | null = null;
    await act(async () => {
      created = await result.current.create({ name: "Garden", config: placement, launch });
    });

    expect(created).toEqual({
      project: expect.objectContaining({ id: PROJECT_ID }),
      factory: true,
      leadSessionId: undefined,
    });
    expect(client.getQueryData(factoryKeys.optIn(PROJECT_ID))).toEqual({ enabled: true });
  });

  it("settles, with no further request, when the hook unmounts mid-create", async () => {
    let finishCreate!: (project: unknown) => void;
    mocks.createProject.mockReturnValue(
      new Promise((resolve) => {
        finishCreate = resolve;
      }),
    );
    const { result, unmount } = renderCreate();
    let pending!: Promise<CreatedFactoryProject | null>;
    act(() => {
      pending = result.current.create({ name: "Garden", config: placement, launch });
    });
    unmount();
    finishCreate({ id: PROJECT_ID, name: "Garden", config: {} });

    await expect(pending).resolves.toBeNull();
    await flush();
    expect(mocks.setFactoryEnabled).not.toHaveBeenCalled();
  });

  it("starts no Lead when the hook unmounts while opt-in is pending", async () => {
    let finishOptIn!: (state: unknown) => void;
    mocks.setFactoryEnabled.mockReturnValue(
      new Promise((resolve) => {
        finishOptIn = resolve;
      }),
    );
    const { result, unmount } = renderCreate();
    let pending!: Promise<CreatedFactoryProject | null>;
    act(() => {
      pending = result.current.create({ name: "Garden", config: placement, launch });
    });
    await waitFor(() => expect(mocks.setFactoryEnabled).toHaveBeenCalled());
    unmount();

    await expect(pending).resolves.toBeNull();
    finishOptIn({ enabled: true });
    await flush();
    expect(mocks.startIdentitySession).not.toHaveBeenCalled();
  });

  it("retires a create that a later one replaces while opt-in is pending", async () => {
    const replacedId = "a".repeat(32);
    let finishOptIn!: (state: unknown) => void;
    mocks.createProject.mockResolvedValueOnce({ id: replacedId, name: "Garden", config: {} });
    mocks.setFactoryEnabled.mockReturnValueOnce(
      new Promise((resolve) => {
        finishOptIn = resolve;
      }),
    );
    const { result } = renderCreate();
    let replaced!: Promise<CreatedFactoryProject | null>;
    act(() => {
      replaced = result.current.create({ name: "Garden", config: placement, launch });
    });
    await waitFor(() => expect(mocks.setFactoryEnabled).toHaveBeenCalledWith(replacedId, true));
    let created: CreatedFactoryProject | null = null;
    await act(async () => {
      created = await result.current.create({ name: "Orchard", config: placement, launch });
    });

    await expect(replaced).resolves.toBeNull();
    expect(created).toMatchObject({ project: { id: PROJECT_ID }, leadSessionId: LEAD_SESSION_ID });
    await act(async () => {
      finishOptIn({ enabled: true });
      await flush();
    });
    expect(mocks.startIdentitySession).toHaveBeenCalledExactlyOnceWith(
      PROJECT_ID,
      LEAD_IDENTITY_ID,
    );
  });

  it("keeps the created project when opt-in fails, and retries only the setup", async () => {
    mocks.setFactoryEnabled.mockResolvedValueOnce({ enabled: false });
    const { result } = renderCreate();
    let failure: unknown;
    await act(async () => {
      failure = await result.current
        .create({ name: "Garden", config: placement, launch })
        .catch((error: unknown) => error);
    });
    expect(failure).toBeInstanceOf(FactorySetupError);
    const { project } = failure as FactorySetupError;
    expect(project.id).toBe(PROJECT_ID);

    let created: CreatedFactoryProject | null = null;
    await act(async () => {
      created = await result.current.enableFactory(project);
    });
    expect(created).toMatchObject({
      project: { id: PROJECT_ID },
      factory: true,
      leadSessionId: LEAD_SESSION_ID,
    });
    expect(mocks.createProject).toHaveBeenCalledTimes(1);
    expect(mocks.setFactoryEnabled).toHaveBeenCalledTimes(2);
  });
});
