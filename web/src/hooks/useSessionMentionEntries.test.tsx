import { renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { ChildSessionInfo } from "@/hooks/useChildSessions";
import type { Conversation } from "@/hooks/useConversations";
import { useFindSessionMention } from "./useSessionMentionEntries";

const loaded = vi.hoisted(() => ({ rows: undefined as unknown[] | undefined }));
vi.mock("@/hooks/useSidebarData", () => ({
  useLoadedConversationsGetter: () => () => ({ rows: loaded.rows as Conversation[] | undefined }),
}));
afterEach(() => {
  loaded.rows = undefined;
});

it("reads current loaded top-level rows at call time and uses the destination's children", () => {
  const child = { id: "child", title: "worker:Review" } as ChildSessionInfo;
  let renders = 0;
  const { result } = renderHook(() => {
    renders += 1;
    return useFindSessionMention("current", [child]);
  });
  expect(result.current("missing")).toBeUndefined();
  expect(result.current("child")).toEqual({ id: "child", title: "Review", isSubagent: true });

  loaded.rows = [
    { id: "current", title: "Current" },
    { id: "valid", title: "Planning" },
    { id: "archived", title: "Archived", archived: true },
    { id: "provisional", title: "Provisional", provisional: true },
    { id: "nested", title: "Nested", parent_session_id: "other" },
    { id: "temp:new", title: "Temporary" },
  ];
  expect(result.current("valid")).toEqual({ id: "valid", title: "Planning", isSubagent: false });
  for (const id of ["current", "archived", "provisional", "nested", "temp:new"]) {
    expect(result.current(id)).toBeUndefined();
  }
  expect(renders).toBe(1);
  loaded.rows = [];
  expect(result.current("valid")).toBeUndefined();
});
