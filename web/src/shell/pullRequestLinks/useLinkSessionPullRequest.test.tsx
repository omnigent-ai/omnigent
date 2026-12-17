import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { usePullRequestAttachStore } from "@/store/pullRequestAttach";

const linking = vi.hoisted(() => ({
  attach: vi.fn<(url: string) => Promise<string | undefined>>(),
  toast: vi.fn(),
  shown: vi.fn(),
}));

vi.mock("@/hooks/useAttachSessionPullRequest", () => ({
  useAttachSessionPullRequest: () => ({ mutateAsync: linking.attach }),
}));
vi.mock("@/components/ui/toast", () => ({ showToast: linking.toast }));
vi.mock("./showLinkedPullRequest", () => ({ showLinkedPullRequest: linking.shown }));

import { useLinkSessionPullRequest } from "./useLinkSessionPullRequest";

const PR = "https://github.com/acme/app/pull/42";

function renderLink() {
  const client = new QueryClient();
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, link: renderHook(() => useLinkSessionPullRequest("conv_1", "#"), { wrapper }) };
}

beforeEach(() => {
  linking.attach.mockReset();
  linking.toast.mockReset();
  linking.shown.mockReset();
});

afterEach(() => {
  usePullRequestAttachStore.setState({ attempts: {} });
});

describe("useLinkSessionPullRequest", () => {
  it("resolves to the linked URL, says so, and shows the PR", async () => {
    linking.attach.mockResolvedValue(PR);
    const { client, link } = renderLink();
    let linked: string | null = null;
    await act(async () => {
      linked = await link.result.current(PR);
    });
    expect(linked).toBe(PR);
    expect(linking.attach).toHaveBeenCalledWith(PR);
    expect(linking.toast).toHaveBeenCalledWith("Linked acme/app#42");
    expect(linking.shown).toHaveBeenCalledWith(client, "conv_1", PR, "stay");
  });

  it("resolves to null, with no toast and nothing shown, when the host refuses the link", async () => {
    linking.attach.mockRejectedValue(new Error("This pull request is in another repository."));
    const { link } = renderLink();
    let linked: string | null | undefined;
    await act(async () => {
      linked = await link.result.current(PR);
    });
    expect(linked).toBeNull();
    expect(linking.toast).not.toHaveBeenCalled();
    expect(linking.shown).not.toHaveBeenCalled();
    // The refusal is the attempt's, for whichever entry point shows it.
    expect(usePullRequestAttachStore.getState().attempts.conv_1).toMatchObject({
      status: "failed",
    });
  });
});
