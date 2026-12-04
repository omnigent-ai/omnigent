import { afterEach, describe, expect, it, vi } from "vitest";
import * as host from "@/lib/host";
import { basenamedRouting, reactRouterRouting } from "@/lib/routing";
import {
  getShareableProjectLink,
  getShareableSessionLink,
  getShareableTicketLink,
  getShareableTicketNumberLink,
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

describe("getShareableProjectLink", () => {
  it("builds an encoded absolute project URL under the deployment base path", () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    expect(getShareableProjectLink("My project #1", standalone)).toBe(
      `${window.location.origin}/proxy/6767/projects/My%20project%20%231`,
    );
  });

  it("lets an embedding host produce the URL", () => {
    vi.mocked(host.getOmnigentTransformShareLink).mockReturnValue(
      (path: string) => `https://host.example.com${path}?o=42`,
    );
    expect(getShareableProjectLink("demo", embedded)).toBe(
      "https://host.example.com/ml/omnigent-embed/projects/demo?o=42",
    );
  });
});

describe("getShareableTicketLink", () => {
  it("opens the ticket's panel on the project board under the base path", () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    expect(getShareableTicketLink("My project", "tkt 1", standalone)).toBe(
      `${window.location.origin}/proxy/6767/projects/My%20project?ticket=tkt+1`,
    );
  });

  it("keeps host query parameters and puts the ticket inside a hash route", () => {
    vi.mocked(host.getOmnigentTransformShareLink).mockReturnValue(
      (path: string) => `https://host.example.com/app?o=42#${path}`,
    );
    const url = new URL(getShareableTicketLink("demo", "tkt_1", embedded));

    expect(url.searchParams.get("o")).toBe("42");
    expect(url.hash).toBe("#/ml/omnigent-embed/projects/demo?ticket=tkt_1");
  });
});

describe("getShareableTicketNumberLink", () => {
  it("builds the short ticket link under the deployment base path and an embed's mount", () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    expect(getShareableTicketNumberLink(412, standalone)).toBe(
      `${window.location.origin}/proxy/6767/tickets/T-412`,
    );
    delete window.__OMNIGENT_BASE_PATH__;
    expect(getShareableTicketNumberLink(412, embedded)).toBe(
      `${window.location.origin}/ml/omnigent-embed/tickets/T-412`,
    );
  });
});
