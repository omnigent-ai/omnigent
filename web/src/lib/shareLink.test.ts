import { afterEach, describe, expect, it, vi } from "vitest";
import * as host from "@/lib/host";
import { basenamedRouting, reactRouterRouting } from "@/lib/routing";
import {
  getShareableAppLink,
  getShareableSessionLink,
  sameServerSessionLinkPath,
} from "./shareLink";

vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof host>()),
  getOmnigentTransformShareLink: vi.fn(() => undefined),
}));

const standalone = reactRouterRouting.rebasePath;
const embedded = basenamedRouting("/ml/omnigent-embed").rebasePath;

afterEach(() => {
  delete window.__OMNIGENT_BASE_PATH__;
  vi.mocked(host.getOmnigentTransformShareLink).mockReturnValue(undefined);
});

describe("getShareableSessionLink", () => {
  it("encodes a fullscreen file target under the deployment base path", () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    const filePath = "artifacts/财务 report #1 & + %.html";
    const url = new URL(getShareableSessionLink("conv_1", standalone, filePath));

    expect(url.pathname).toBe("/proxy/6767/c/conv_1");
    expect([...url.searchParams]).toEqual([
      ["file", filePath],
      ["fullscreen", "1"],
    ]);
  });

  it("preserves host query parameters when adding a file target", () => {
    vi.mocked(host.getOmnigentTransformShareLink).mockReturnValue(
      (path: string) => `https://host.example.com${path}?o=42`,
    );
    const url = new URL(getShareableSessionLink("conv_1", embedded, "report.html"));

    expect(url.pathname).toBe("/ml/omnigent-embed/c/conv_1");
    expect([...url.searchParams]).toEqual([
      ["o", "42"],
      ["file", "report.html"],
      ["fullscreen", "1"],
    ]);
  });

  it("falls back to the deployment URL when the host returns an invalid URL", () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    vi.mocked(host.getOmnigentTransformShareLink).mockReturnValue(() => "https://[");

    const url = new URL(getShareableSessionLink("conv_1", embedded, "report #1.html"));

    expect(url.origin).toBe(window.location.origin);
    expect(url.pathname).toBe("/proxy/6767/ml/omnigent-embed/c/conv_1");
    expect([...url.searchParams]).toEqual([
      ["file", "report #1.html"],
      ["fullscreen", "1"],
    ]);
  });

  it("preserves a relative host transform's prefix and query", () => {
    vi.mocked(host.getOmnigentTransformShareLink).mockReturnValue((path) => `/embed${path}?host=1`);

    const url = new URL(getShareableSessionLink("conv_1", embedded, "report #1.html"));

    expect(url.origin).toBe(window.location.origin);
    expect(url.pathname).toBe("/embed/ml/omnigent-embed/c/conv_1");
    expect([...url.searchParams]).toEqual([
      ["host", "1"],
      ["file", "report #1.html"],
      ["fullscreen", "1"],
    ]);
  });

  it("preserves hash-router queries and outer host queries for file links", () => {
    vi.mocked(host.getOmnigentTransformShareLink).mockReturnValue(
      (path: string) => `https://host.example.com/embed?host=1#${path}?o=42`,
    );
    const url = new URL(getShareableSessionLink("conv_1", embedded, "report #1.html"));
    const route = new URL(url.hash.slice(1), url.origin);

    expect(url.searchParams.get("host")).toBe("1");
    expect(route.pathname).toBe("/ml/omnigent-embed/c/conv_1");
    expect([...route.searchParams]).toEqual([
      ["o", "42"],
      ["file", "report #1.html"],
      ["fullscreen", "1"],
    ]);
  });

  it("prefixes a standalone deployment's origin and base path", () => {
    expect(getShareableSessionLink("conv_1", standalone)).toBe(
      `${window.location.origin}/c/conv_1`,
    );
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    expect(getShareableSessionLink("conv_1", standalone)).toBe(
      `${window.location.origin}/proxy/6767/c/conv_1`,
    );
  });

  it("keeps an embed's mount path when the host has no transform", () => {
    expect(getShareableSessionLink("conv_1", embedded)).toBe(
      `${window.location.origin}/ml/omnigent-embed/c/conv_1`,
    );
  });

  it("hands the whole rebased path to the host's transform", () => {
    // A different origin, hash routing, and a query after the path: not a prefix.
    vi.mocked(host.getOmnigentTransformShareLink).mockReturnValue(
      (path: string) => `https://host.example.com/embed#${path}?o=42`,
    );
    expect(getShareableSessionLink("conv_1", embedded)).toBe(
      "https://host.example.com/embed#/ml/omnigent-embed/c/conv_1?o=42",
    );
  });
});

describe("getShareableAppLink", () => {
  // Copied links must be absolute for every transform shape, with or without query parameters.
  it.each([
    ["no transform", false, undefined, "ORIGIN/ml/omnigent-embed/projects/web"],
    ["no transform", true, undefined, "ORIGIN/ml/omnigent-embed/projects/web?ticket=t-1"],
    [
      "absolute",
      false,
      (path: string) => `https://host.example.com/embed${path}?o=42`,
      "https://host.example.com/embed/ml/omnigent-embed/projects/web?o=42",
    ],
    [
      "absolute",
      true,
      (path: string) => `https://host.example.com/embed${path}?o=42`,
      "https://host.example.com/embed/ml/omnigent-embed/projects/web?o=42&ticket=t-1",
    ],
    [
      "absolute hash",
      false,
      (path: string) => `https://host.example.com/app?o=42#${path}`,
      "https://host.example.com/app?o=42#/ml/omnigent-embed/projects/web",
    ],
    [
      "absolute hash",
      true,
      (path: string) => `https://host.example.com/app?o=42#${path}`,
      "https://host.example.com/app?o=42#/ml/omnigent-embed/projects/web?ticket=t-1",
    ],
    [
      "relative",
      false,
      (path: string) => `/embed${path}?host=1`,
      "ORIGIN/embed/ml/omnigent-embed/projects/web?host=1",
    ],
    [
      "relative",
      true,
      (path: string) => `/embed${path}?host=1`,
      "ORIGIN/embed/ml/omnigent-embed/projects/web?host=1&ticket=t-1",
    ],
  ] as const)(
    "returns an absolute link for a %s transform (params: %s)",
    (_kind, withParams, transform, expected) => {
      vi.mocked(host.getOmnigentTransformShareLink).mockReturnValue(transform);
      const params = withParams ? new URLSearchParams({ ticket: "t-1" }) : undefined;

      expect(getShareableAppLink("/projects/web", embedded, params)).toBe(
        expected.replace("ORIGIN", window.location.origin),
      );
    },
  );
});

describe("the chat a session link opens on this server", () => {
  const origin = window.location.origin;

  it.each([
    ["a link", `${origin}/c/conv_1`],
    ["a trailing slash", `${origin}/c/conv_1/`],
    ["an app path", "/c/conv_1"],
  ])("reads %s", (_label, href) => {
    expect(sameServerSessionLinkPath(href, standalone)).toBe("/c/conv_1");
  });

  it.each([
    ["another server", "https://other.example.com/c/conv_1"],
    ["another page under it", `${origin}/c/conv_1/files`],
    ["another page ending in one", `${origin}/projects/web/c/conv_1`],
    ["a file link", `${origin}/c/conv_1?file=notes.md&fullscreen=1`],
    ["a fragment", `${origin}/c/conv_1#item_1`],
    ["an escaped ID", `${origin}/c/conv%201`],
    ["an Omnigent link", `omnigent://${window.location.host}/c/conv_1`],
  ])("ignores %s", (_label, href) => {
    expect(sameServerSessionLinkPath(href, standalone)).toBeNull();
  });

  it("reads a link under the deployment base path, not one beside it", () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    expect(sameServerSessionLinkPath(`${origin}/proxy/6767/c/conv_1`, standalone)).toBe(
      "/c/conv_1",
    );
    expect(sameServerSessionLinkPath(`${origin}/c/conv_1`, standalone)).toBeNull();
  });

  it("reads the embedding host's link only for its own workspace", () => {
    vi.mocked(host.getOmnigentTransformShareLink).mockReturnValue(
      (path: string) => `https://host.example.com/embed#${path}?o=42`,
    );
    const link = "https://host.example.com/embed#/ml/omnigent-embed/c/conv_1";
    expect(sameServerSessionLinkPath(`${link}?o=42`, embedded)).toBe("/c/conv_1");
    expect(sameServerSessionLinkPath(`${link}?o=7`, embedded)).toBeNull();
    expect(sameServerSessionLinkPath(`${origin}/c/conv_1`, embedded)).toBeNull();
  });
});
