// A view action's wake request (a chat file link, the Files tab) and Reconnect host on the
// open session's asleep sandbox, through the real ChatPage and its shared resume.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

/** The open session `conv_a`, an editor's idle session on an asleep managed sandbox. */
function renderAsleepSession() {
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
  return retry;
}

const resumePhase = () => useSandboxResumeStore.getState().bySession.conv_a?.phase;

/** Open the composer's host menu. */
async function openHostMenu() {
  fireEvent.pointerDown(await screen.findByTestId("composer-host-select"), { button: 0 });
  return screen.findByTestId("composer-host-menu");
}

it("resumes the open session's asleep sandbox through the shared resume its notices read", async () => {
  const retry = renderAsleepSession();
  act(() => requestSandboxWake("conv_a"));
  await waitFor(() => expect(resumePhase()).toBe("requesting"));
  expect(retry).toHaveBeenCalledExactlyOnceWith("conv_a");
});

it("joins a file link's wake to Reconnect host's", async () => {
  const retry = renderAsleepSession();
  await openHostMenu();
  fireEvent.click(screen.getByRole("menuitem", { name: "Reconnect host" }));
  await waitFor(() => expect(resumePhase()).toBe("requesting"));
  act(() => requestSandboxWake("conv_a"));
  expect(retry).toHaveBeenCalledExactlyOnceWith("conv_a");
});

it("offers no second wake while a file link's is on its way", async () => {
  const retry = renderAsleepSession();
  act(() => requestSandboxWake("conv_a"));
  await waitFor(() => expect(resumePhase()).toBe("requesting"));
  // The host dot shows the shared resume, so Reconnect host waits for it.
  expect(within(await openHostMenu()).queryByText("Reconnect host")).toBeNull();
  expect(screen.getByTestId("composer-host-select")).toHaveAccessibleName(
    "Host sandbox-host, Starting",
  );
  act(() => requestSandboxWake("conv_a"));
  expect(retry).toHaveBeenCalledExactlyOnceWith("conv_a");
});
