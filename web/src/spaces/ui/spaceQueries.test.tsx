import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import { type Space, linkSpaceToSession } from "@/spaces/api/spaceApi";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";
import { sessionSpacesKey, useShowSpaceInSession } from "./spaceQueries";
import { spaceFixture } from "./testUtils";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  linkSpaceToSession: vi.fn(),
}));

const BOARD = spaceFixture({ id: "board" });

describe("shelf writes for a session", () => {
  it("runs a hide made while a show is in flight after the show answers, from another page", async () => {
    let answerShow: (spaces: Space[]) => void = () => undefined;
    vi.mocked(linkSpaceToSession)
      .mockImplementationOnce(
        () =>
          new Promise<Space[]>((resolve) => {
            answerShow = resolve;
          }),
      )
      .mockResolvedValueOnce([]);
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    // The page that opened the space unmounts, then the session's panel hides it.
    const opener = renderHook(() => useShowSpaceInSession(), { wrapper });
    const show = opener.result.current.mutateAsync({
      spaceId: "board",
      sessionId: "conv_1",
      shown: true,
    });
    opener.unmount();
    const panel = renderHook(() => useShowSpaceInSession(), { wrapper });
    const hide = panel.result.current.mutateAsync({
      spaceId: "board",
      sessionId: "conv_1",
      shown: false,
    });

    await waitFor(() => expect(linkSpaceToSession).toHaveBeenCalledTimes(1));
    expect(vi.mocked(linkSpaceToSession).mock.calls[0]).toEqual([
      "board",
      "conv_1",
      true,
      { handlesActions: true },
    ]);
    await act(async () => answerShow([BOARD]));
    await Promise.all([show, hide]);

    expect(vi.mocked(linkSpaceToSession).mock.calls[1]).toEqual([
      "board",
      "conv_1",
      false,
      { handlesActions: true },
    ]);
    expect(queryClient.getQueryData(sessionSpacesKey("conv_1"))).toEqual([]);
  });
});
