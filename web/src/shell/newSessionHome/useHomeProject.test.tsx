// useHomeProject with the real Factory create, so its launch-setting checks apply.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type * as CapabilitiesModule from "@/lib/CapabilitiesContext";
import { LEAD_IDENTITY_ID } from "@/lib/factoryApi";
import type * as FactoryApiModule from "@/lib/factoryApi";
import type * as ProjectsApiModule from "@/lib/projectsApi";

import { type HomeProjectRequest, useHomeProject } from "./useHomeProject";

const mocks = vi.hoisted(() => ({
  createProject: vi.fn(),
  setFactoryEnabled: vi.fn(),
  startIdentitySession: vi.fn(),
}));

vi.mock("@/lib/CapabilitiesContext", async (importOriginal) => ({
  ...(await importOriginal<typeof CapabilitiesModule>()),
  useServerInfo: () => ({
    features: { factory: true },
    factory_project_runtime_validation: true,
    factory_project_permission_modes: true,
  }),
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
const placement = { host_id: "host_1", workspace: "/work/garden" };

function renderHomeProject(onCreated: (project: unknown) => void) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => useHomeProject({ projects: [], factoryOn: true, onCreated }), {
    wrapper,
  });
}

beforeEach(() => {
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
    session_id: "lead_1",
    created: true,
  });
});

describe("useHomeProject", () => {
  it("saves a role mode the server declares for the Lead's harness", async () => {
    const onCreated = vi.fn();
    const { result } = renderHomeProject(onCreated);
    act(() => result.current.enter({ title: "Garden" }));
    act(() => result.current.setFolder("current"));
    const request: HomeProjectRequest = {
      brief: "Plan the beds.",
      sandbox: null,
      hostId: placement.host_id,
      workspace: placement.workspace,
      launch: { agentId: "agent_pi", harness: "pi-native", permissionMode: "ask" },
      roleModes: { "pi-native": "ask" },
    };
    await act(() => result.current.submit(request));

    expect(result.current.error).toBeNull();
    expect(mocks.createProject).toHaveBeenCalledExactlyOnceWith(
      "Garden",
      { ...placement, agent_id: "agent_pi", harness: "pi-native", permission_mode: "ask" },
      true,
      expect.anything(),
    );
    await waitFor(() =>
      expect(onCreated).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ id: PROJECT_ID }),
      ),
    );
  });
});
