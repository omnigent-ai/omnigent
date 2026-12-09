import { describe, expect, it } from "vitest";
import { externalUrl, isPullRequestLink, linkLabel, linkType } from "./externalLinks";

describe("externalUrl", () => {
  it("keeps only absolute HTTP and HTTPS links", () => {
    expect(externalUrl("https://docs.example.com/a")?.href).toBe("https://docs.example.com/a");
    expect(externalUrl("http://wiki.example.com/")?.host).toBe("wiki.example.com");
    for (const unsafe of [
      "javascript:alert(1)",
      "data:text/html,<b>x</b>",
      "ftp://files.example.com/a",
      "/v1/projects/p/files/f/content",
      "",
      null,
      undefined,
    ]) {
      expect(externalUrl(unsafe)).toBeNull();
    }
  });
});

describe("linkType", () => {
  it("names well-known kinds of page and falls back to the site", () => {
    const type = (href: string) => linkType(new URL(href));
    expect(type("https://docs.google.com/document/d/abc/edit")).toBe("Google Doc");
    expect(type("https://docs.google.com/spreadsheets/d/abc")).toBe("Google Sheet");
    expect(type("https://docs.google.com/presentation/d/abc")).toBe("Google Slides");
    expect(type("https://example.atlassian.net/wiki/spaces/ENG/pages/1")).toBe("Confluence page");
    expect(type("https://example.atlassian.net/browse/ENG-1")).toBe("Jira issue");
    expect(type("https://databricksapps.com/")).toBe("Databricks app");
    expect(type("https://example.slack.com/archives/C01/p1700000000000100")).toBe("Slack");
    expect(type("https://app.slack.com/client/T01/C01")).toBe("Slack");
    expect(type("https://notslack.com/archives/C01")).toBeNull();
    // A look-alike host doesn't pass for a known site.
    expect(type("https://notdatabricksapps.com/")).toBeNull();
    expect(type("https://status.example.com/incidents/1")).toBeNull();
  });

  it("labels a link by its kind, or its site when the kind isn't known", () => {
    expect(linkLabel(new URL("https://docs.google.com/document/d/abc"))).toBe("Google Doc");
    expect(linkLabel(new URL("https://status.example.com/x"))).toBe("status.example.com");
  });
});

describe("isPullRequestLink", () => {
  it("knows pull and merge requests, with or without a tab", () => {
    const pr = (href: string) => isPullRequestLink(new URL(href));
    expect(pr("https://git.example.com/org/repo/pull/42")).toBe(true);
    expect(pr("https://git.example.com/org/repo/pull/42/files")).toBe(true);
    expect(pr("https://gitlab.example.com/org/repo/-/merge_requests/7")).toBe(true);
    expect(pr("https://git.example.com/org/repo/pulls")).toBe(false);
    expect(pr("https://git.example.com/org/repo/pull/0")).toBe(false);
    expect(pr("https://docs.example.com/pull/42x")).toBe(false);
  });
});
