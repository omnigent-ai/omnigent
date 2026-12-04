import { render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { FactoryTicketOutputLink } from "./FactoryTicketOutputLink";

afterEach(() => vi.unstubAllGlobals());

it.each([
  ["https://github.com/example/repo/pull/7", "example/repo #7"],
  ["https://github.com/example/repo/pull/007", "example/repo #7"],
  ["https://github.com/example/repo/pull/007/files", "example/repo #007"],
  ["https://git.example.test/team/repo/pull-requests/007", "team/repo #007"],
  ["https://gitlab.example.test/group/subgroup/repo/-/merge_requests/8", "group/subgroup/repo #8"],
  ["https://git.example.test/team/repo/pull-requests/9", "team/repo #9"],
])("shows a readable, wrapping link for %s without fetching status", (url, label) => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  render(<FactoryTicketOutputLink payload={{ type: "pull_request", url }} />);
  const link = screen.getByRole("link", { name: new RegExp(label) });
  expect(link).toHaveAttribute("href", url);
  expect(link).toHaveAttribute("target", "_blank");
  expect(link).toHaveAttribute("rel", "noopener noreferrer");
  expect(screen.queryByTestId("pr-status-pills")).not.toBeInTheDocument();
  expect(fetch).not.toHaveBeenCalled();
});

it.each([
  { type: "file", url: "https://example.test/repo/pull/7" },
  { type: "pull_request", url: "javascript:alert(1)" },
  { type: "pull_request", url: "/relative/pull/7" },
  { type: "pull_request", url: "https://user:password@example.test/repo/pull/7" },
  { type: "pull_request", url: "https://example.test/repo/pull/7\n" },
  { type: "pull_request", url: 7 },
  { type: "pull_request" },
])("does not link an unsupported or unsafe output %o", (payload) => {
  render(<FactoryTicketOutputLink payload={payload} />);
  expect(screen.queryByRole("link")).not.toBeInTheDocument();
});
