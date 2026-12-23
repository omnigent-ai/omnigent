import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { saveProjectOrder } from "@/lib/projectsApi";
import { showToast } from "@/components/ui/toast";
import { useSaveProjectOrder } from "./useProjectOrder";

vi.mock("@/lib/projectsApi", () => ({ saveProjectOrder: vi.fn(), getProjectOrder: vi.fn() }));
vi.mock("@/components/ui/toast", () => ({ showToast: vi.fn() }));

const projects = [
  { id: "a", name: "A" },
  { id: "b", name: "B" },
];
function setup() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  client.setQueryData(["projects"], projects);
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, ...renderHook(() => useSaveProjectOrder(), { wrapper }) };
}

beforeEach(() => vi.resetAllMocks());

describe("saving project order", () => {
  it("previews a move immediately and restores confirmed order after a failed save", async () => {
    let reject!: (reason: Error) => void;
    vi.mocked(saveProjectOrder).mockReturnValue(
      new Promise((_resolve, rejectPromise) => {
        reject = rejectPromise;
      }),
    );
    const { result, client } = setup();
    act(() => result.current.mutate([...projects].reverse()));
    await waitFor(() => expect(saveProjectOrder).toHaveBeenCalledWith(["b", "a"]));
    expect(client.getQueryData(["projects"])).toEqual([...projects].reverse());
    act(() => reject(new Error("offline")));
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(client.getQueryData(["projects"])).toEqual(projects);
    expect(showToast).toHaveBeenCalledWith("Couldn't save project order", { duration: 0 });
  });

  it("saves the selected first-class ids in order", async () => {
    vi.mocked(saveProjectOrder).mockResolvedValue({
      ordered_project_ids: ["b", "a"],
      sort_mode: "manual",
    });
    const { result } = setup();
    act(() => result.current.mutate([...projects].reverse()));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(saveProjectOrder).toHaveBeenCalledWith(["b", "a"]);
  });

  it("resets the order and invalidates both queries", async () => {
    vi.mocked(saveProjectOrder).mockResolvedValue({
      ordered_project_ids: ["a", "b"],
      sort_mode: "alphabetical",
    });
    const { result, client } = setup();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    act(() => result.current.mutate(null));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(saveProjectOrder).toHaveBeenCalledWith(null);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["projects"] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["project-order"] });
  });
});
