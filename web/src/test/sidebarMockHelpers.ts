/** Default hook stubs and data builders for Sidebar component tests. */
import { vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import type { Conversation, ProjectSummary, useConversations } from "@/hooks/useConversations";
import type { SidebarListQuery } from "@/hooks/useSidebarData";
import { useServerInfo } from "@/lib/CapabilitiesContext";

/** Records the row menu's mute/unmute writes. */
export const setConversationMutedMock = vi.fn();

export function conversationHooksMock() {
  return {
    PROJECTS_REFETCH_INTERVAL_MS: 60_000,
    useConversations: vi.fn(),
    // Same gate as the real hook, so tests drive it through the server info.
    useAutomationsEnabled: () => {
      const info = useServerInfo();
      return info !== "loading" && info.automations_enabled !== false;
    },
    useStopAndDeleteConversation: () => ({
      mutate: vi.fn(),
      reset: vi.fn(),
      isPending: false,
      isError: false,
      variables: undefined,
    }),
    usePinnedConversations: () => ({
      data: { conversations: [], filterHonored: true },
      isSuccess: true,
    }),
    useTogglePinnedConversation: () => ({
      mutate: vi.fn(),
      mutateAsync: vi.fn(() => Promise.resolve({})),
    }),
    useReorderPinnedConversations: () => ({ mutate: vi.fn() }),
    useSetConversationMuted: () => ({ mutate: setConversationMutedMock }),
    setConversationPinned: vi.fn(() => Promise.resolve({})),
    PINNED_CONVERSATIONS_KEY: ["pinned-conversations"],
    retryListFetch: () => false,
    useRenameConversation: () => ({ mutate: vi.fn() }),
    // Resolves a proposal for the row menu's "Suggest title" action; it never
    // writes, so tests assert the dialog shows it without a rename.
    suggestSessionTitle: vi.fn(() =>
      Promise.resolve({ title: "Suggested session name", reason: null }),
    ),
    useLeaveSession: () => ({ mutate: vi.fn(), isPending: false }),
    useArchiveConversation: () => ({ mutate: vi.fn() }),
    useBulkArchiveConversations: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useBulkDeleteConversations: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useBulkMoveToProject: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useBulkStopSessions: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useStopSession: () => ({ mutate: vi.fn() }),
    useProjects: () => ({ data: [] }),
    useProjectNameResolution: (name: string, projects?: ProjectSummary[]) =>
      projects?.find((project) => project.name === name),
    useProjectSessions: () => ({
      data: undefined,
      isLoading: false,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextPage: vi.fn(),
    }),
    useMoveToProject: () => ({ mutate: vi.fn() }),
    useMoveToNest: () => ({ mutate: vi.fn(), isPending: false }),
    useSessionSearch: () => ({ data: undefined, isFetching: false }),
    useDeleteProject: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useRenameProject: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useCreateProject: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    useProjectConfig: () => ({ data: undefined, isLoading: false }),
    useUpdateProjectConfig: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    fetchProjectSessionIds: () => Promise.resolve([]),
  };
}

export function conversation(id: string, partial: Partial<Conversation> = {}): Conversation {
  return {
    id,
    object: "conversation",
    title: id,
    created_at: 0,
    updated_at: 0,
    labels: {},
    permission_level: null,
    status: "idle",
    ...partial,
  };
}

export function conversationPage(
  conversations: Conversation[],
  bounds: { first_id: string | null; last_id: string | null } = {
    first_id: conversations[0]?.id ?? null,
    last_id: conversations.at(-1)?.id ?? null,
  },
) {
  const result = {
    data: {
      pages: [{ data: conversations, ...bounds, has_more: false }],
      pageParams: [undefined],
    },
    isLoading: false,
    isError: false,
    isFetching: false,
    error: null,
    fetchNextPage: vi.fn(),
    hasNextPage: false,
    isFetchingNextPage: false,
  } satisfies SidebarListQuery;
  return result as unknown as ReturnType<typeof useConversations>;
}

/** Pick an owner and dismiss both menu levels. */
export function chooseSidebarOwners(value: "all" | "mine" | "shared") {
  fireEvent.click(screen.getByTestId(`session-owner-${value}`));
  fireEvent.keyDown(document.activeElement!, { key: "Escape" });
  fireEvent.keyDown(document.activeElement!, { key: "Escape" });
}
