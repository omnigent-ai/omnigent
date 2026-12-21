// Back and Forward through a real router, asserting the page each burst of presses ends on.

import { act, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { BrowserRouter, type NavigateFunction, useLocation, useNavigate } from "react-router-dom";

import {
  requestHistoryNavigation,
  resetHistoryNavigationForTests,
  useHistoryNavigation,
} from "./useHistoryNavigation";

let pathname = "";
let navigateTo: NavigateFunction = () => {};
let traversals = Promise.resolve();

function Shell() {
  useHistoryNavigation(true);
  pathname = useLocation().pathname;
  navigateTo = useNavigate();
  return null;
}

beforeEach(() => {
  // Chromium takes each step from where the last one landed; jsdom starts queued steps from one entry.
  const go = window.history.go.bind(window.history);
  vi.spyOn(window.history, "go").mockImplementation((delta) => {
    traversals = traversals.then(
      () =>
        new Promise<void>((resolve) => {
          const landed = () => {
            clearTimeout(noEntry);
            window.removeEventListener("popstate", landed);
            resolve();
          };
          const noEntry = setTimeout(landed, 50);
          window.addEventListener("popstate", landed);
          go(delta);
        }),
    );
  });
  // A sign-in page comes before the app's first entry.
  window.history.replaceState(null, "", "/login");
  window.history.pushState(null, "", "/");
  render(
    <BrowserRouter>
      <Shell />
    </BrowserRouter>,
  );
});

afterEach(() => {
  vi.restoreAllMocks();
  resetHistoryNavigationForTests();
  traversals = Promise.resolve();
});

it("stops a burst of Back presses on the app's first page", async () => {
  act(() => void navigateTo("/c/a"));
  act(() => void navigateTo("/c/b"));
  for (let press = 0; press < 5; press++) requestHistoryNavigation(-1);
  await act(() => traversals);
  expect(pathname).toBe("/");
});

it("goes back from a followed link after a Forward that found no page", async () => {
  requestHistoryNavigation(1);
  await act(() => traversals);
  act(() => void navigateTo("/c/a"));
  requestHistoryNavigation(-1);
  await act(() => traversals);
  expect(pathname).toBe("/");
});
