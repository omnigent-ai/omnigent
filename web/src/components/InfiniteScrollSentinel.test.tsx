import { createRef, useState } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import {
  InfiniteScrollSentinel,
  MAX_PAGES_PER_LOAD_MORE,
  useLoadMoreWhenVisible,
} from "./InfiniteScrollSentinel";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function stubIntersectionObserver() {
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
  return () => intersect();
}

it("limits automatic loads, allows manual loads, and resets on a scope change", async () => {
  const intersect = stubIntersectionObserver();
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
  const intersect = stubIntersectionObserver();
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
    const intersect = stubIntersectionObserver();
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

it.each(["result", "rejection", "throw"])(
  "ends a click's loading after a %s failure while it shows nothing new",
  async (failure) => {
    const fetchMore = vi.fn(() => {
      if (failure === "throw") throw new Error("page unavailable");
      return failure === "rejection"
        ? Promise.reject(new Error("page unavailable"))
        : Promise.resolve({ isError: true });
    });
    render(
      <InfiniteScrollSentinel
        hasMore
        isFetching={false}
        fetchMore={fetchMore}
        scrollRoot={createRef<HTMLElement>()}
        shownCount={0}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByRole("button", { name: "Load more" })).toBeEnabled();
    expect(fetchMore).toHaveBeenCalledTimes(1);
  },
);

it("keeps loading on a click until the list shows another row", async () => {
  const fetchMore = vi.fn();
  function List() {
    const [pages, setPages] = useState(0);
    fetchMore.mockImplementation(() =>
      Promise.resolve().then(() => setPages((count) => count + 1)),
    );
    // Only the third page holds a row this list shows.
    return (
      <InfiniteScrollSentinel
        hasMore
        isFetching={false}
        fetchMore={fetchMore}
        scrollRoot={createRef<HTMLElement>()}
        shownCount={pages >= 3 ? 1 : 0}
      />
    );
  }
  render(<List />);
  fireEvent.click(screen.getByRole("button", { name: "Load more" }));
  expect(await screen.findByRole("button", { name: "Load more" })).toBeEnabled();
  expect(fetchMore).toHaveBeenCalledTimes(3);
});

it(`stops a click after ${MAX_PAGES_PER_LOAD_MORE} pages that show nothing new`, async () => {
  // Pages past three clicks' worth never settle, so a missing limit fails instead of spinning.
  const fetchMore = vi.fn(() =>
    fetchMore.mock.calls.length > 3 * MAX_PAGES_PER_LOAD_MORE
      ? new Promise(() => {})
      : Promise.resolve(undefined),
  );
  render(
    <InfiniteScrollSentinel
      hasMore
      isFetching={false}
      fetchMore={fetchMore}
      scrollRoot={createRef<HTMLElement>()}
      shownCount={0}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Load more" }));
  expect(await screen.findByRole("button", { name: "Load more" })).toBeEnabled();
  expect(fetchMore).toHaveBeenCalledTimes(MAX_PAGES_PER_LOAD_MORE);
  fireEvent.click(screen.getByRole("button", { name: "Load more" }));
  await waitFor(() => expect(fetchMore).toHaveBeenCalledTimes(2 * MAX_PAGES_PER_LOAD_MORE));
});

it("shows a click loading until its pages settle, before the list reports fetching", () => {
  render(
    <InfiniteScrollSentinel
      hasMore
      isFetching={false}
      fetchMore={() => new Promise(() => {})}
      scrollRoot={createRef<HTMLElement>()}
      shownCount={0}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Load more" }));
  expect(screen.getByRole("button", { name: "Loading…" })).toBeDisabled();
});
