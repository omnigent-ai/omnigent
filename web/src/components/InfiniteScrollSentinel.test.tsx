import { createRef } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { InfiniteScrollSentinel, useLoadMoreWhenVisible } from "./InfiniteScrollSentinel";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("limits automatic loads, allows manual loads, and resets on a scope change", async () => {
  let intersect: () => void = () => {};
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      constructor(callback: IntersectionObserverCallback) {
        intersect = () =>
          callback(
            [{ isIntersecting: true } as IntersectionObserverEntry],
            this as unknown as IntersectionObserver,
          );
      }
      observe() {}
      disconnect() {}
    },
  );
  const fetchMore = vi.fn().mockResolvedValueOnce({ isError: true }).mockResolvedValue(undefined);
  const root = createRef<HTMLElement>();
  const props = { hasMore: true, isFetching: false, fetchMore, scrollRoot: root };
  const view = render(<InfiniteScrollSentinel {...props} scopeKey="mine" />);
  // Pages must settle in sequence to exercise the automatic-load budget.
  /* oxlint-disable no-await-in-loop */
  for (let count = 1; count <= 3; count += 1) {
    await act(async () => {
      intersect();
      intersect();
    });
    await waitFor(() => expect(fetchMore).toHaveBeenCalledTimes(count));
  }
  /* oxlint-enable no-await-in-loop */
  await act(async () => intersect());
  expect(fetchMore).toHaveBeenCalledTimes(3);
  fireEvent.click(screen.getByRole("button", { name: "Load more" }));
  await waitFor(() => expect(fetchMore).toHaveBeenCalledTimes(4));
  view.rerender(<InfiniteScrollSentinel {...props} scopeKey="shared" />);
  await act(async () => intersect());
  expect(fetchMore).toHaveBeenCalledTimes(5);
});

it("requires a click when automatic loading is disabled", async () => {
  const observe = vi.fn();
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      observe = observe;
      disconnect() {}
    },
  );
  const fetchMore = vi.fn().mockResolvedValue(undefined);
  render(
    <InfiniteScrollSentinel
      hasMore
      isFetching={false}
      fetchMore={fetchMore}
      scrollRoot={createRef<HTMLElement>()}
      maxAutoLoads={0}
    />,
  );
  expect(observe).not.toHaveBeenCalled();
  expect(fetchMore).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Load more" }));
  await waitFor(() => expect(fetchMore).toHaveBeenCalledTimes(1));
});

it("applies the hook limit without a supplied budget", async () => {
  let intersect: () => void = () => {};
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      constructor(callback: IntersectionObserverCallback) {
        intersect = () =>
          callback(
            [{ isIntersecting: true } as IntersectionObserverEntry],
            this as unknown as IntersectionObserver,
          );
      }
      observe() {}
      disconnect() {}
    },
  );
  const fetchMore = vi.fn().mockResolvedValue(undefined);
  const root = createRef<HTMLElement>();
  function Loader({ scope }: { scope: string }) {
    const { sentinelRef } = useLoadMoreWhenVisible<HTMLDivElement>({
      hasMore: true,
      isFetching: false,
      fetchMore,
      scrollRoot: root,
      limit: 1,
      scopeKey: scope,
    });
    return <div ref={sentinelRef} />;
  }
  const view = render(<Loader scope="first" />);
  await act(async () => intersect());
  await act(async () => intersect());
  expect(fetchMore).toHaveBeenCalledTimes(1);
  view.rerender(<Loader scope="second" />);
  await act(async () => intersect());
  expect(fetchMore).toHaveBeenCalledTimes(2);
});

it.each(["result", "rejection", "throw"])(
  "pauses unlimited automatic loading after a %s failure by default",
  async (failure) => {
    let intersect: () => void = () => {};
    vi.stubGlobal(
      "IntersectionObserver",
      class {
        constructor(callback: IntersectionObserverCallback) {
          intersect = () =>
            callback(
              [{ isIntersecting: true } as IntersectionObserverEntry],
              this as unknown as IntersectionObserver,
            );
        }
        observe() {}
        disconnect() {}
      },
    );
    const fetchMore = vi
      .fn()
      .mockImplementationOnce(() => {
        if (failure === "throw") throw new Error("page unavailable");
        return failure === "rejection"
          ? Promise.reject(new Error("page unavailable"))
          : Promise.resolve({ isError: true });
      })
      .mockResolvedValue(undefined);
    const root = createRef<HTMLElement>();
    function Loader() {
      const { sentinelRef, load } = useLoadMoreWhenVisible<HTMLButtonElement>({
        hasMore: true,
        isFetching: false,
        fetchMore,
        scrollRoot: root,
      });
      return (
        <button type="button" ref={sentinelRef} onClick={() => load(false)}>
          Retry
        </button>
      );
    }
    render(<Loader />);
    await act(async () => intersect());
    await act(async () => intersect());
    expect(fetchMore).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(fetchMore).toHaveBeenCalledTimes(2));
  },
);
