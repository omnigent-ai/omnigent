import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ContextType, ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { Conversation } from "@/hooks/useConversations";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { LEVEL_COMMENT, LEVEL_OWNER } from "@/lib/permissionsApi";
import { clearSessionMuteState, setMutedProjects } from "@/lib/sessionMute";

import { useSessionCommandFacts } from "./useSessionCommandFacts";

vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => null }));

const filed: Conversation = {
  id: "conv_filed",
  object: "conversation",
  title: "Filed session",
  created_at: 0,
  updated_at: 0,
  labels: {},
  permission_level: null,
  project_id: "proj_1",
};

/** Only the parts of the sidebar these facts read. */
const sidebarNamingUserA = {
  viewerId: "user_a",
  pinned: { data: undefined },
} as unknown as ContextType<typeof SidebarDataContext>;

function Providers({
  children,
  factoryAvailable = false,
  info,
}: {
  children: ReactNode;
  factoryAvailable?: boolean;
  info?: Partial<ServerInfo>;
}) {
  return (
    <QueryClientProvider client={new QueryClient()}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          session_mute: true,
          factory_available: factoryAvailable,
          features: { ...FALLBACK_SERVER_INFO.features, factory: false },
          ...info,
        }}
      >
        <MemoryRouter>{children}</MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
}

afterEach(clearSessionMuteState);

describe("useSessionCommandFacts", () => {
  it("marks Factory role sessions for the shared command availability gate", () => {
    const { result } = renderHook(
      () =>
        useSessionCommandFacts({
          ...filed,
          labels: { "omnigent.project_identity_id": "reviewer-role" },
        }),
      { wrapper: ({ children }) => <Providers factoryAvailable>{children}</Providers> },
    );
    expect(result.current?.factoryRole).toBe(true);
  });
  it("refreshes role action facts when Factory availability changes live", () => {
    let factoryAvailable = false;
    const labelled = { ...filed, labels: { "omnigent.project_identity_id": "reviewer-role" } };
    const { result, rerender } = renderHook(() => useSessionCommandFacts(labelled), {
      wrapper: ({ children }) => (
        <Providers factoryAvailable={factoryAvailable}>{children}</Providers>
      ),
    });
    expect(result.current?.factoryRole).toBe(false);
    factoryAvailable = true;
    rerender();
    expect(result.current?.factoryRole).toBe(true);
    factoryAvailable = false;
    rerender();
    expect(result.current?.factoryRole).toBe(false);
  });

  it("follows its project being muted and unmuted, apart from the session's own mute", () => {
    const { result } = renderHook(() => useSessionCommandFacts(filed), { wrapper: Providers });
    expect(result.current).toMatchObject({ muted: false, mutedByProject: false });

    act(() => setMutedProjects([{ id: "proj_1", name: "Payments", muted: true }], null));
    expect(result.current).toMatchObject({ muted: false, mutedByProject: true });

    act(() => setMutedProjects([], null));
    expect(result.current).toMatchObject({ muted: false, mutedByProject: false });
  });

  it("treats a session as the viewer's once the sidebar names the viewer, before /v1/me answers", () => {
    const owned: Conversation = { ...filed, owner: "user_a", permission_level: LEVEL_OWNER };
    const withoutSidebar = renderHook(() => useSessionCommandFacts(owned), { wrapper: Providers });
    expect(withoutSidebar.result.current).toMatchObject({ owner: false });

    const { result } = renderHook(() => useSessionCommandFacts(owned), {
      wrapper: ({ children }) => (
        <Providers>
          <SidebarDataContext.Provider value={sidebarNamingUserA}>
            {children}
          </SidebarDataContext.Provider>
        </Providers>
      ),
    });
    expect(result.current).toMatchObject({ owner: true, ownerUnknown: false });
  });

  it("gives an ownerless Comment grant no owner actions, though its level is above Owner's", () => {
    const commenter: Conversation = { ...filed, permission_level: LEVEL_COMMENT };
    const { result } = renderHook(() => useSessionCommandFacts(commenter), { wrapper: Providers });
    expect(result.current).toMatchObject({ owner: false, ownerUnknown: true });
  });

  // An older server omits the field, and always let a grantee leave.
  it.each([
    [false, true],
    [true, false],
    [undefined, false],
  ])("turns Leave off only when the server reports session_leave_enabled %s", (enabled, off) => {
    const { result } = renderHook(() => useSessionCommandFacts(filed), {
      wrapper: ({ children }) => (
        <Providers info={{ session_leave_enabled: enabled }}>{children}</Providers>
      ),
    });
    expect(result.current?.server.leaveOff).toBe(off);
  });
});
