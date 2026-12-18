// Pinned-only and archived families must stay reachable, and metadata changes
// must reach the title menu without a rename or membership change.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import { wireListRow } from "@/test/sessionListWire";
import { useSessionFamilyRows } from "./useSessionFamilyRows";

afterEach(cleanup);

it.each(["conversations", "project-sessions", "pinned-conversations"] as const)(
  "keeps complete families and fresh metadata from %s",
  (root) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const family = { id: "family", representative_id: "parent", pinned: true };
    const parent = wireListRow("parent", { family, created_at: 1 });
    const nested = wireListRow("nested", { family, created_at: 2, git_branch: "main" });
    const writeRows = (rows: Conversation[]) => {
      client.setQueryData(
        [root],
        root === "pinned-conversations"
          ? { conversations: rows, filterHonored: true }
          : { pages: [{ data: rows, has_more: false }], pageParams: [undefined] },
      );
    };
    writeRows([nested, parent]);
    const { result, rerender, unmount } = renderHook(({ id }) => useSessionFamilyRows(id), {
      initialProps: { id: "nested" },
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    expect(result.current.map((row) => row.id)).toEqual(["parent", "nested"]);
    const before = result.current;

    act(() => {
      writeRows([
        { ...nested, updated_at: 2_000_000_000, git_branch: "feature", host_id: "host-b" },
        parent,
      ]);
    });
    expect(result.current).not.toBe(before);
    expect(result.current[1]).toMatchObject({
      title: nested.title,
      updated_at: 2_000_000_000,
      git_branch: "feature",
      host_id: "host-b",
    });
    const refreshed = result.current;
    act(() => client.setQueryData(["unrelated"], { ready: true }));
    expect(result.current).toBe(refreshed);

    act(() => writeRows([{ ...parent, archived: true }, nested]));
    expect(result.current.map((row) => row.id)).toEqual(["nested"]);
    act(() =>
      writeRows([
        { ...parent, archived: true },
        { ...nested, archived: true },
      ]),
    );
    rerender({ id: "parent" });
    expect(result.current.map((row) => row.id)).toEqual(["parent", "nested"]);
    unmount();
    client.clear();
  },
);

it("keeps an archived backfill member and its live peers reachable with fresh metadata", () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const family = { id: "family", representative_id: "parent", pinned: false };
  const parent = wireListRow("parent", { family, created_at: 1 });
  const nested = wireListRow("nested", { family, created_at: 2, archived: true });
  client.setQueryData(["conversations"], {
    pages: [{ data: [parent], has_more: false }],
    pageParams: [undefined],
  });
  client.setQueryData(["conversation-backfill", nested.id], nested);
  const { result, unmount } = renderHook(() => useSessionFamilyRows(nested.id), {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  expect(result.current.map((row) => row.id)).toEqual(["parent", "nested"]);
  act(() => {
    client.setQueryData(["conversation-backfill", nested.id], {
      ...nested,
      git_branch: "feature",
      host_id: "host-b",
    });
  });
  expect(result.current[1]).toMatchObject({
    archived: true,
    git_branch: "feature",
    host_id: "host-b",
  });
  unmount();
  client.clear();
});
