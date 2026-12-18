import { expect, it } from "vitest";
import type { PullRequest } from "@/hooks/usePullRequests";
import {
  insertPullRequestMention,
  MAX_PULL_REQUEST_MENTION_OPTIONS,
  pullRequestMentionOptions,
  pullRequestOwner,
  pullRequestParticipants,
} from "./pullRequestMentions";

it("lists the author, user reviewers and commenters once each", () => {
  const pr = {
    author: "Alice",
    reviewers: [
      { login: "bob", kind: "user", state: "PENDING" },
      { login: "core", kind: "team", state: "PENDING" },
    ],
    comments: [
      { author: "alice", body: "", created_at: null, url: null },
      { author: null, body: "", created_at: null, url: null },
      { author: "carol", body: "", created_at: null, url: null },
    ],
  } as unknown as PullRequest;
  expect(pullRequestParticipants(pr)).toEqual(["Alice", "bob", "carol"]);
});

it("reads the repository owner from a PR URL", () => {
  expect(pullRequestOwner("https://github.com/acme/app/pull/7")).toBe("acme");
  expect(pullRequestOwner("not a url")).toBeNull();
});

it("ranks participants first and matches handles by prefix or names by substring", () => {
  const candidates = [
    { login: "alice", kind: "user", name: "Alice Liddell" },
    { login: "dave", kind: "user", name: "Dave Alison" },
    { login: "zed", kind: "user", name: null },
    { login: "alerts", kind: "team", name: "Alerting" },
  ] as const;
  expect(pullRequestMentionOptions("al", ["Alice"], candidates, "acme")).toEqual([
    { handle: "Alice", name: "Alice Liddell", kind: "user", participant: true },
    { handle: "dave", name: "Dave Alison", kind: "user", participant: false },
    { handle: "acme/alerts", name: "Alerting", kind: "team", participant: false },
  ]);
  expect(pullRequestMentionOptions("", [], candidates, null).map((o) => o.handle)).toEqual([
    "alice",
    "dave",
    "zed",
  ]);
  const many = Array.from({ length: 20 }, (_, index) => `user${index}`);
  expect(pullRequestMentionOptions("", many, [], null)).toHaveLength(
    MAX_PULL_REQUEST_MENTION_OPTIONS,
  );
});

it.each([
  ["hi @bo", { query: "bo", start: 3, end: 6 }, "hi @bob ", 8],
  ["@bo there", { query: "bo", start: 0, end: 3 }, "@bob there", 5],
  ["a\n@ b", { query: "", start: 2, end: 3 }, "a\n@bob b", 7],
])("inserts the chosen handle into %j", (text, mention, expected, caret) => {
  expect(insertPullRequestMention(text, mention, "bob")).toEqual({ text: expected, caret });
});
