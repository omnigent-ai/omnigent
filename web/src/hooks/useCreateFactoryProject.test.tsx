import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AUTO_HARNESS_ID } from "@/lib/agentLabels";
import type * as CapabilitiesModule from "@/lib/CapabilitiesContext";
import { factoryKeys, LEAD_IDENTITY_ID } from "@/lib/factoryApi";
import type * as FactoryApiModule from "@/lib/factoryApi";
import type * as ProjectsApiModule from "@/lib/projectsApi";

import {
  type CreatedFactoryProject,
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
  mocks.serverInfo = { features: { factory: true }, factory_project_runtime_validation: true };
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

  it.each([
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
  ])("refuses %s before any request", async (_case, settings) => {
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

  it("creates a plain project when Factory is off for it", async () => {
    const { result } = renderCreate();
    let created: CreatedFactoryProject | null = null;
    await act(async () => {
      created = await result.current.create({
        name: "Garden",
        config: placement,
        launch,
        factory: false,
      });
    });

    expect(mocks.createProject).toHaveBeenCalledExactlyOnceWith(
      "Garden",
      expect.objectContaining({ permission_mode: "plan" }),
      false,
      { retryRateLimited: true },
    );
    expect(mocks.setFactoryEnabled).not.toHaveBeenCalled();
    expect(created).toEqual({
      project: expect.objectContaining({ id: PROJECT_ID }),
      factory: false,
    });
  });

  it("settles without Factory setup when the caller unmounts mid-create", async () => {
    let finishCreate!: (project: unknown) => void;
    mocks.createProject.mockReturnValue(
      new Promise((resolve) => {
        finishCreate = resolve;
      }),
    );
    let mounted = true;
    const { result, unmount } = renderCreate();
    let pending!: Promise<CreatedFactoryProject | null>;
    act(() => {
      pending = result.current.create(
        { name: "Garden", config: placement, launch },
        { isCurrent: () => mounted },
      );
    });
    unmount();
    mounted = false;
    finishCreate({ id: PROJECT_ID, name: "Garden", config: {} });

    await expect(pending).resolves.toBeNull();
    expect(mocks.setFactoryEnabled).not.toHaveBeenCalled();
  });

  it("reports a setup error when another Factory setup is still running", async () => {
    mocks.setFactoryEnabled.mockReturnValueOnce(new Promise(() => {}));
    const { result } = renderCreate();
    act(() => {
      void result.current.enableFactory({ id: "f".repeat(32), name: "Orchard", config: {} });
    });
    let failure: unknown;
    await act(async () => {
      failure = await result.current
        .create({ name: "Garden", config: placement, launch })
        .catch((error: unknown) => error);
    });

    expect(failure).toBeInstanceOf(FactorySetupError);
    expect((failure as FactorySetupError).project.id).toBe(PROJECT_ID);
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

    let created: CreatedFactoryProject | null = null;
    await act(async () => {
      created = await result.current.enableFactory(project);
    });
    expect(created).toMatchObject({ factory: true, leadSessionId: LEAD_SESSION_ID });
    expect(mocks.createProject).toHaveBeenCalledTimes(1);
    expect(mocks.setFactoryEnabled).toHaveBeenCalledTimes(2);
  });
});
