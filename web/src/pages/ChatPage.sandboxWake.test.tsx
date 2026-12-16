// A view action's wake request (a chat file link, the Files tab) on the open session.
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import type * as RunnerHealthProviderModule from "@/hooks/RunnerHealthProvider";
import { requestSandboxWake } from "@/hooks/useSandboxAutoWake";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import * as sessionsApi from "@/lib/sessionsApi";
import { conversationRegistry } from "@/store/conversationRegistry";
import { initChatStore, useChatStore } from "@/store/chatStore";
import { resetSandboxResumes, useSandboxResumeStore } from "@/store/sandboxResume";
import { ChatPage } from "./ChatPage";

// The session's managed host is down: its sandbox reads asleep.
vi.mock("@/hooks/RunnerHealthProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof RunnerHealthProviderModule>()),
  useSessionRunnerOnline: () => false,
  useSessionHostOnline: () => false,
}));

const initialStoreState = useChatStore.getState();

afterEach(() => {
  cleanup();
  resetSandboxResumes();
  conversationRegistry.clear();
  useChatStore.setState(initialStoreState);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("resumes the open session's asleep sandbox through the shared resume its notices read", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("{}", { status: 404 })),
  );
  const retry = vi.spyOn(sessionsApi, "retrySession").mockReturnValue(new Promise(() => {}));
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  initChatStore(qc);
  qc.setQueryData(["session", "conv_a"], {
    id: "conv_a",
    agentId: "agent_example",
    permissionLevel: 4,
    status: "idle",
    labels: {},
    hostId: "sandbox-host",
    hostResumable: true,
  });
  conversationRegistry.acquire("conv_a").setState({ boundAgentId: "agent_example" });
  useChatStore.setState({ conversationId: "conv_a", loadingConversation: false });
  render(
    <QueryClientProvider client={qc}>
      <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
        <SidebarDataProvider>
          <MemoryRouter initialEntries={["/c/conv_a"]}>
            <Routes>
              <Route path="/c/:conversationId" element={<ChatPage />} />
            </Routes>
          </MemoryRouter>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );

  act(() => requestSandboxWake("conv_a"));
  await waitFor(() =>
    expect(useSandboxResumeStore.getState().bySession.conv_a?.phase).toBe("requesting"),
  );
  expect(retry).toHaveBeenCalledExactlyOnceWith("conv_a");
});
