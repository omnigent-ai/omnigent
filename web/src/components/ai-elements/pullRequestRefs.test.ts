// @vitest-environment node
import { describe, expect, it } from "vitest";
import remarkParse from "remark-parse";
import { unified } from "unified";
import type { PullRequestInfo } from "@/hooks/usePullRequests";
import {
  PULL_REQUEST_REF,
  PULL_REQUEST_REF_HREF_PREFIX,
  gitHubPullRequestUrl,
  linkedPullRequestUrl,
  parsePullRequestRefHref,
  pullRequestRefUrl,
  remarkPullRequestRefs,
  splitPullRequestRefs,
} from "./pullRequestRefs";

function info(overrides: Partial<PullRequestInfo> = {}): PullRequestInfo {
  return {
    object: "session.github.info",
    available: true,
    repo: { name_with_owner: "acme/app", host: "github.com" },
    workspace_repo: { name_with_owner: "acme/app", host: "github.com" },
    ...overrides,
  };
}

/** The parked hrefs `text` produces, in order. */
function refHrefs(text: string): string[] {
  return splitPullRequestRefs(text).flatMap((node) =>
    node.type === "link" && node.url ? [node.url] : [],
  );
}

describe("splitPullRequestRefs", () => {
  it("parks bare and explicit references, keeping the surrounding text", () => {
    expect(splitPullRequestRefs("Fixed in #4242, see acme/app#12 (#1234).")).toEqual([
      { type: "text", value: "Fixed in " },
      {
        type: "link",
        url: `${PULL_REQUEST_REF_HREF_PREFIX}4242`,
        title: null,
        children: [{ type: "text", value: "#4242" }],
      },
      { type: "text", value: ", see " },
      {
        type: "link",
        url: `${PULL_REQUEST_REF_HREF_PREFIX}acme/app/12`,
        title: null,
        children: [{ type: "text", value: "acme/app#12" }],
      },
      // The boundary character before a reference stays in the text.
      { type: "text", value: " (" },
      {
        type: "link",
        url: `${PULL_REQUEST_REF_HREF_PREFIX}1234`,
        title: null,
        children: [{ type: "text", value: "#1234" }],
      },
      { type: "text", value: ")." },
    ]);
  });

  it.each([
    ["(#1234)", [`${PULL_REQUEST_REF_HREF_PREFIX}1234`]],
    [
      "#1234, #5678",
      [`${PULL_REQUEST_REF_HREF_PREFIX}1234`, `${PULL_REQUEST_REF_HREF_PREFIX}5678`],
    ],
    ["PR #1234: done", [`${PULL_REQUEST_REF_HREF_PREFIX}1234`]],
    ["omnigent-ai/omnigent#9882", [`${PULL_REQUEST_REF_HREF_PREFIX}omnigent-ai/omnigent/9882`]],
    ["octocat/hello-world#5", [`${PULL_REQUEST_REF_HREF_PREFIX}octocat/hello-world/5`]],
    ["octo-org/.github#12", [`${PULL_REQUEST_REF_HREF_PREFIX}octo-org/.github/12`]],
    // A managed user's login is the user's name, `_`, and the enterprise's short code.
    ["name_corp/app#12", [`${PULL_REQUEST_REF_HREF_PREFIX}name_corp/app/12`]],
    ["octo-user_acme/app#2", [`${PULL_REQUEST_REF_HREF_PREFIX}octo-user_acme/app/2`]],
    ["See name_corp/app#12.", [`${PULL_REQUEST_REF_HREF_PREFIX}name_corp/app/12`]],
    // Accepted: a name with one `_` reads the same as a managed user's login.
    ["my_pkg/utils#12", [`${PULL_REQUEST_REF_HREF_PREFIX}my_pkg/utils/12`]],
    // Accepted: an all-digit hex color reads the same as a PR number.
    ["#123456", [`${PULL_REQUEST_REF_HREF_PREFIX}123456`]],
    ["Fixed in #1234", [`${PULL_REQUEST_REF_HREF_PREFIX}1234`]],
    ["é #1234", [`${PULL_REQUEST_REF_HREF_PREFIX}1234`]],
    // Scripts written without spaces between words border a reference directly.
    ["修复#4242", [`${PULL_REQUEST_REF_HREF_PREFIX}4242`]],
    ["修复了#1234。", [`${PULL_REQUEST_REF_HREF_PREFIX}1234`]],
    ["#1234を修正", [`${PULL_REQUEST_REF_HREF_PREFIX}1234`]],
    // Japanese marks like the prolonged sound mark count with their scripts.
    ["#4242ーを修正", [`${PULL_REQUEST_REF_HREF_PREFIX}4242`]],
    ["ーー#4242", [`${PULL_REQUEST_REF_HREF_PREFIX}4242`]],
    [
      "修复#1234和#5678",
      [`${PULL_REQUEST_REF_HREF_PREFIX}1234`, `${PULL_REQUEST_REF_HREF_PREFIX}5678`],
    ],
    ["수정#1234", [`${PULL_REQUEST_REF_HREF_PREFIX}1234`]],
    ["修复acme/app#12", [`${PULL_REQUEST_REF_HREF_PREFIX}acme/app/12`]],
    ["See #4242.", [`${PULL_REQUEST_REF_HREF_PREFIX}4242`]],
    ["(#4242).", [`${PULL_REQUEST_REF_HREF_PREFIX}4242`]],
    ["#4242.)", [`${PULL_REQUEST_REF_HREF_PREFIX}4242`]],
    ["#1234,#5678", [`${PULL_REQUEST_REF_HREF_PREFIX}1234`, `${PULL_REQUEST_REF_HREF_PREFIX}5678`]],
    ["#4242, then", [`${PULL_REQUEST_REF_HREF_PREFIX}4242`]],
    ["#4242.\nNext", [`${PULL_REQUEST_REF_HREF_PREFIX}4242`]],
    // Any bare number parks; it links only to a PR the session links.
    [
      "See #1 and #123.",
      [`${PULL_REQUEST_REF_HREF_PREFIX}1`, `${PULL_REQUEST_REF_HREF_PREFIX}123`],
    ],
    // After a PR word the number alone links, and a plural word starts a list.
    ["PR 10010284 merged earlier today", [`${PULL_REQUEST_REF_HREF_PREFIX}pr-10010284`]],
    [
      "Open PRs 10010747 and 10010666 still need review",
      [`${PULL_REQUEST_REF_HREF_PREFIX}pr-10010747`, `${PULL_REQUEST_REF_HREF_PREFIX}pr-10010666`],
    ],
    ...["PRs 12, 34 and 56", "PRs 12, 34, & 56", "pull requests 12, 34, and 56"].map(
      (text): [string, string[]] => [
        text,
        ["12", "34", "56"].map((number) => `${PULL_REQUEST_REF_HREF_PREFIX}pr-${number}`),
      ],
    ),
    ["pr 12", [`${PULL_REQUEST_REF_HREF_PREFIX}pr-12`]],
    ["Pull Request 12", [`${PULL_REQUEST_REF_HREF_PREFIX}pr-12`]],
    ["(PR 1234)", [`${PULL_REQUEST_REF_HREF_PREFIX}pr-1234`]],
    ["Merged PR 1234.", [`${PULL_REQUEST_REF_HREF_PREFIX}pr-1234`]],
    // A singular word names one PR: the year is text.
    ["PR 12, 2024", [`${PULL_REQUEST_REF_HREF_PREFIX}pr-12`]],
    [
      "PRs 12 and #34",
      [`${PULL_REQUEST_REF_HREF_PREFIX}pr-12`, `${PULL_REQUEST_REF_HREF_PREFIX}34`],
    ],
    // A list doesn't run on past a line break.
    ["PRs 1,\n2", [`${PULL_REQUEST_REF_HREF_PREFIX}pr-1`]],
    // An owner that starts like the word form is still an explicit reference.
    ["pr-team/app#12", [`${PULL_REQUEST_REF_HREF_PREFIX}pr-team/app/12`]],
    [
      "PR 12 and name_corp/app#34",
      [`${PULL_REQUEST_REF_HREF_PREFIX}pr-12`, `${PULL_REQUEST_REF_HREF_PREFIX}name_corp/app/34`],
    ],
  ])("links %j", (text, hrefs) => {
    expect(refHrefs(text)).toEqual(hrefs);
  });

  it.each([
    "#0123",
    "#fff",
    "#123abc",
    "#1234abc",
    "a#1234",
    "&#1234;",
    "file.md#L1234",
    "page/#1234",
    "##1234",
    "github.com/acme/app#12",
    "acme/app#012",
    "-acme/app#12",
    "acme/..#12",
    "#12345678901",
    "styles/main.css#1234",
    "vercel/next.js#123",
    "app/build.gradle#12",
    "and/or#1234",
    "origin/main#1",
    "upstream/main#12",
    "24/7#1234",
    "feature/login#12",
    "docs/README#3",
    "acme-/app#12",
    // A managed user's login has one `_`, between a name and a short code.
    "acme_/app#12",
    "_acme/app#12",
    "a_b_c/app#1",
    "a__b/c#1",
    "acme-_corp/app#12",
    // Emails and paths through an underscored name stay text.
    "name_corp@example.com#12",
    "name_corp@example.com/app#12",
    "src/name_corp/app#12",
    "./name_corp/app#12",
    "~/name_corp/app#12",
    "C:\\name_corp\\app#12",
    "name_corp/app.md#12",
    "github.com/name_corp/app#12",
    "naïve/app#12",
    "résumé#1234",
    "docs/说明#1234",
    "docs/说明acme/app#12",
    "docs/𠀀明#1234",
    "docs/ーデ#1234",
    "docs\\𠀀明#1234",
    "#1234é",
    "#4242.md",
    "#1234.5",
    "Read #4242.json",
    "acme/app#12.txt",
    "cache/build.tsbuildinfo#1234",
    "PR 1.5",
    "PR 1,234",
    "PR 12/7",
    "PR 12abc",
    // Unspaced, it reads as an identifier rather than prose.
    "PR1234",
    "APR 12",
    "SPR 12",
    "PR S 12",
    "PR 12#3",
    "PR 12.json",
    "PR 12-3",
    "PR 12\u201413",
    "PR 12\u201313",
    // A line break ends the sentence the word was in.
    "the last PR\n12 tests failed",
    "pull\nrequest 5",
  ])("leaves %j as text", (text) => {
    expect(splitPullRequestRefs(text)).toEqual([{ type: "text", value: text }]);
  });

  it.each(["example/repo.test", "docs/project"])(
    "allows %s only when repository paths are allowlisted",
    (repository) => {
      const text = `${repository}#42`;
      expect(splitPullRequestRefs(text)).toEqual([{ type: "text", value: text }]);
      const links = splitPullRequestRefs(text, null, { allowRepositoryPaths: true }).flatMap(
        (node) => (node.type === "link" ? [node.url] : []),
      );
      expect(links).toEqual([`${PULL_REQUEST_REF_HREF_PREFIX}${repository}/42`]);
    },
  );

  it("doesn't hang on a long run of PR lists", () => {
    const text = "PRs 1, ".repeat(20_000);
    expect(splitPullRequestRefs(text).filter((node) => node.type === "link")).toHaveLength(20_000);
  });

  it("keeps the boundary check free of lookbehind, which Safari < 16.4 can't parse", () => {
    expect(PULL_REQUEST_REF.source).not.toMatch(/\(\?<[=!]/);
  });
});

describe("remarkPullRequestRefs", () => {
  it("skips code, raw HTML, and text that is already a link", () => {
    const opaque = [
      { type: "inlineCode", value: "#1234" },
      { type: "code", value: "#1234" },
      { type: "html", value: "<b>#1234</b>" },
      { type: "html", value: "<code>" },
      { type: "text", value: "#1234" },
      { type: "html", value: "</code>" },
      { type: "link", url: "https://x.test", children: [{ type: "text", value: "#1234" }] },
      { type: "linkReference", children: [{ type: "text", value: "#1234" }] },
    ];
    const tree = {
      type: "root",
      children: [{ type: "paragraph", children: structuredClone(opaque) }],
    };
    remarkPullRequestRefs()(tree);
    expect(tree.children[0].children).toEqual(opaque);
  });

  it("skips text inside an inline raw HTML anchor, whose tags parse as siblings", () => {
    const anchored = [
      { type: "text", value: "See " },
      { type: "html", value: '<A href="https://example.com/raw">' },
      { type: "text", value: "#2468 " },
      { type: "emphasis", children: [{ type: "text", value: "#1357" }] },
      { type: "html", value: "</a>" },
    ];
    const tree = {
      type: "root",
      children: [
        {
          type: "paragraph",
          children: [...structuredClone(anchored), { type: "text", value: " then #4321" }],
        },
      ],
    };
    remarkPullRequestRefs()(tree);
    expect(tree.children[0].children).toEqual([
      ...anchored,
      { type: "text", value: " then " },
      {
        type: "link",
        url: `${PULL_REQUEST_REF_HREF_PREFIX}4321`,
        title: null,
        children: [{ type: "text", value: "#4321" }],
      },
    ]);
  });

  it.each([
    ["<a>", "</a>"],
    ["<a/>", "</a>"],
    ['<a\nhref="https://example.com/raw">', "</a>"],
    ["<code>", "</code>"],
    ["<PRE>", "</pre>"],
    ["<kbd>", "</kbd>"],
    ['<samp class="x"/>', "</SAMP >"],
  ])("skips text between raw %j and %j tags", (open, close) => {
    const anchored = [
      { type: "html", value: open },
      { type: "text", value: "#2468" },
      { type: "html", value: close },
    ];
    const tree = {
      type: "root",
      children: [{ type: "paragraph", children: structuredClone(anchored) }],
    };
    remarkPullRequestRefs()(tree);
    expect(tree.children[0].children).toEqual(anchored);
  });

  it.each([
    ['<code data-note="</code>">#2468</code>', 0],
    ["see <!-- <code> --> #2468", 1],
    ["<!-- note --> #2468", 0],
    ['<div>\n<a href="x"\n\nsee #2468', 0],
    ["<!--> <a href=x>\n\nsee #2468", 0],
  ] as const)("respects HTML tokens in %s", (text, count) => {
    const processor = unified().use(remarkParse).use(remarkPullRequestRefs);
    const tree = processor.runSync(processor.parse(text));
    const links: string[] = [];
    const visit = (node: { type: string; url?: string; children?: unknown[] }) => {
      if (node.type === "link" && node.url) links.push(node.url);
      node.children?.forEach((child) => visit(child as Parameters<typeof visit>[0]));
    };
    visit(tree);
    expect(links).toEqual(Array(count).fill(`${PULL_REQUEST_REF_HREF_PREFIX}2468`));
  });

  it("keeps linking after a raw HTML block that closes its own tags", () => {
    const tree = {
      type: "root",
      children: [
        { type: "html", value: "<pre>\n<code>#1111</code>\n</pre>" },
        { type: "paragraph", children: [{ type: "text", value: "See #4321" }] },
      ],
    };
    remarkPullRequestRefs()(tree);
    expect(tree.children[1].children?.[1]).toMatchObject({
      type: "link",
      url: `${PULL_REQUEST_REF_HREF_PREFIX}4321`,
    });
  });

  it("ignores a raw closing tag that closes nothing open", () => {
    const opaque = [
      { type: "html", value: "<code>" },
      { type: "text", value: "#2468" },
      { type: "html", value: "</a>" },
      { type: "text", value: " #1357" },
      { type: "html", value: "</code>" },
    ];
    const tree = {
      type: "root",
      children: [
        {
          type: "paragraph",
          children: [
            { type: "html", value: "</code>" },
            { type: "text", value: "#1111 " },
            ...structuredClone(opaque),
            { type: "text", value: " #4321" },
          ],
        },
      ],
    };
    remarkPullRequestRefs()(tree);
    const children = tree.children[0].children;
    expect(children[1]).toMatchObject({ type: "link", url: `${PULL_REQUEST_REF_HREF_PREFIX}1111` });
    expect(children.slice(3, 3 + opaque.length)).toEqual(opaque);
    expect(children.at(-1)).toMatchObject({
      type: "link",
      url: `${PULL_REQUEST_REF_HREF_PREFIX}4321`,
    });
  });

  // Thousands of alternating escaped and literal refs in one node still map one to one.
  const longNumbers = Array.from({ length: 5000 }, (_, index) => String(1000 + index));
  const longRow: [string, string, string, string[]] = [
    "5000 alternating escaped and literal refs",
    longNumbers.map((number, index) => (index % 2 ? `#${number}` : `\\#${number}`)).join(" "),
    longNumbers.map((number) => `#${number}`).join(" "),
    longNumbers.filter((_, index) => index % 2),
  ];

  it.each([
    ["an escaped hash and reference", "a &#35;1234 \\#2345 #5678", "a #1234 #2345 #5678", ["5678"]],
    ["a numeric reference", "a &#1234; #5678", "a \u04d2 #5678", ["5678"]],
    // A PR word's number holds no `#`, so the hashes after it still map one to one.
    ["a PR word between hashes", "\\#1 PR 5 \\#6 #7", "#1 PR 5 #6 #7", ["pr-5", "7"]],
    // A source that doesn't account for every `#` links nothing.
    ["a misread source", "a b c", "a #1234", []],
    // Neither does a node the source can't place.
    ["a node without a position", null, "a #1234", []],
    longRow,
  ])("reads escaped hashes for %s from the source", (_label, raw, value, linked) => {
    const source = raw ?? "a #1234";
    const position =
      raw === null ? undefined : { start: { offset: 0 }, end: { offset: source.length } };
    const tree = {
      type: "root",
      children: [{ type: "paragraph", children: [{ type: "text", value, position }] }],
    };
    remarkPullRequestRefs()(tree, { value: source });
    const urls = tree.children[0].children.flatMap((node) => ("url" in node ? [node.url] : []));
    expect(urls).toEqual(linked.map((number) => `${PULL_REQUEST_REF_HREF_PREFIX}${number}`));
  });

  it.each([
    ["#42", []],
    ["owner/repo#42", []],
    ["PR 12", []],
    ["#4242.", []],
    ["PR 1,", []],
    ["PR 12:", []],
    ["PR 12/", []],
    ["PR 12\\", []],
    ["PR 12-", []],
    ["#42..", []],
    ["\\#7 then #42.", []],
    ["#42...", ["42"]],
  ])("respects the cut and its lookahead window in %j", (source, linked) => {
    const value = source.replace(/\\#/g, "#");
    const position = { start: { offset: 0 }, end: { offset: source.length } };
    const tree = {
      type: "root",
      children: [{ type: "paragraph", children: [{ type: "text", value, position }] }],
    };
    remarkPullRequestRefs({ incompleteAt: source.length })(tree, { value: source });
    const urls = tree.children[0].children.flatMap((node) => ("url" in node ? [node.url] : []));
    expect(urls).toEqual(linked.map((number) => `${PULL_REQUEST_REF_HREF_PREFIX}${number}`));
  });

  it("links text nested in emphasis and headings", () => {
    const tree = {
      type: "root",
      children: [
        {
          type: "heading",
          children: [{ type: "emphasis", children: [{ type: "text", value: "#4321" }] }],
        },
      ],
    };
    remarkPullRequestRefs()(tree);
    expect(tree.children[0].children[0].children).toMatchObject([
      { type: "link", url: `${PULL_REQUEST_REF_HREF_PREFIX}4321` },
    ]);
  });
});

describe("parsePullRequestRefHref", () => {
  it("reads back what the plugin parks and rejects anything else", () => {
    expect(parsePullRequestRefHref(`${PULL_REQUEST_REF_HREF_PREFIX}1234`)).toEqual({
      repo: null,
      number: "1234",
    });
    expect(parsePullRequestRefHref(`${PULL_REQUEST_REF_HREF_PREFIX}acme/app/12`)).toEqual({
      repo: "acme/app",
      number: "12",
    });
    expect(parsePullRequestRefHref(`${PULL_REQUEST_REF_HREF_PREFIX}12`)).toEqual({
      repo: null,
      number: "12",
    });
    expect(parsePullRequestRefHref(`${PULL_REQUEST_REF_HREF_PREFIX}pr-12`)).toEqual({
      repo: null,
      number: "12",
      afterWord: true,
    });
    expect(parsePullRequestRefHref(`${PULL_REQUEST_REF_HREF_PREFIX}pr-team/app/12`)).toEqual({
      repo: "pr-team/app",
      number: "12",
    });
    expect(parsePullRequestRefHref(`${PULL_REQUEST_REF_HREF_PREFIX}name_corp/app/12`)).toEqual({
      repo: "name_corp/app",
      number: "12",
    });
    for (const href of [
      undefined,
      "#omnigent-file",
      `${PULL_REQUEST_REF_HREF_PREFIX}012`,
      `${PULL_REQUEST_REF_HREF_PREFIX}a/b/c/12`,
      `${PULL_REQUEST_REF_HREF_PREFIX}a/../12`,
      `${PULL_REQUEST_REF_HREF_PREFIX}pr-012`,
      `${PULL_REQUEST_REF_HREF_PREFIX}pr-`,
      `${PULL_REQUEST_REF_HREF_PREFIX}name_/app/12`,
      `${PULL_REQUEST_REF_HREF_PREFIX}_name/app/12`,
      `${PULL_REQUEST_REF_HREF_PREFIX}a_b_c/app/12`,
      "https://github.com/acme/app/pull/12",
      // A hand-written fragment can't forge a parked reference.
      "#omnigent-pr-1234",
    ]) {
      expect(parsePullRequestRefHref(href)).toBeNull();
    }
  });
});

describe("gitHubPullRequestUrl", () => {
  it("builds a github.com pull URL only from well-formed parts", () => {
    expect(gitHubPullRequestUrl("acme/app", "12")).toBe("https://github.com/acme/app/pull/12");
    expect(gitHubPullRequestUrl("name_corp/app", "12")).toBe(
      "https://github.com/name_corp/app/pull/12",
    );
    const malformed = ["a/b?x", "../x", "a/..", "a/b/c", "javascript:alert(1)", "a/b#c", "a b/c"];
    for (const repo of malformed) {
      expect(gitHubPullRequestUrl(repo, "12")).toBeNull();
    }
    expect(gitHubPullRequestUrl("acme/app", "0")).toBeNull();
  });
});

/** A PR the session links, as its PR info lists it. */
function linked(url: string, relationship: "created" | "attached" | "inferred" = "attached") {
  const [, repository, number] = url.match(/github\.com\/([^/]+\/[^/]+)\/pull\/(\d+)(?:[/?#]|$)/)!;
  return { url, host: "github.com", repository, number: Number(number), relationship };
}

describe("linkedPullRequestUrl", () => {
  it("links a bare number to the session's linked PR with it, in whichever repo", () => {
    const session = info({
      prs: [
        linked("https://github.com/acme/app/pull/4242"),
        linked("https://github.com/other/lib/pull/14971", "created"),
        // A managed user's repository.
        linked("https://github.com/name_corp/app/pull/12"),
      ],
    });
    expect(pullRequestRefUrl({ repo: null, number: "4242" }, session)).toBe(
      "https://github.com/acme/app/pull/4242",
    );
    // Not the workspace's repo: the link names where the PR actually is.
    expect(pullRequestRefUrl({ repo: null, number: "14971" }, session)).toBe(
      "https://github.com/other/lib/pull/14971",
    );
    expect(pullRequestRefUrl({ repo: null, number: "12" }, session)).toBe(
      "https://github.com/name_corp/app/pull/12",
    );
  });

  it("leaves a bare number the session doesn't link as text, whatever the workspace's repo", () => {
    const session = info({ prs: [linked("https://github.com/acme/app/pull/4242")] });
    expect(pullRequestRefUrl({ repo: null, number: "4243" }, session)).toBeNull();
    expect(pullRequestRefUrl({ repo: null, number: "4242" }, info())).toBeNull();
    expect(pullRequestRefUrl({ repo: null, number: "4242" }, undefined)).toBeNull();
  });

  it("leaves a number two linked repos share as text, since either could be meant", () => {
    const session = info({
      prs: [
        linked("https://github.com/acme/app/pull/12"),
        linked("https://github.com/other/lib/pull/12"),
      ],
    });
    expect(linkedPullRequestUrl(session, "12")).toBeNull();
    // The same PR listed twice, in another letter case, is still one PR.
    const twice = info({
      prs: [
        linked("https://github.com/Acme/App/pull/12"),
        linked("https://github.com/acme/app/pull/12", "inferred"),
      ],
    });
    expect(linkedPullRequestUrl(twice, "12")).toBe("https://github.com/Acme/App/pull/12");
  });

  it("counts one PR however its stored link ends: a trailing slash, a query or a fragment", () => {
    const session = info({
      prs: [
        linked("https://github.com/acme/app/pull/12"),
        linked("https://github.com/acme/app/pull/12/", "inferred"),
        linked("https://github.com/acme/app/pull/12?tab=files", "attached"),
        linked("https://github.com/acme/app/pull/12#discussion_r1", "created"),
      ],
    });
    expect(linkedPullRequestUrl(session, "12")).toBe("https://github.com/acme/app/pull/12");
  });

  it("links only providers whose #N names a pull request", () => {
    const gitlab = {
      url: "https://gitlab.example.com/acme/app/-/merge_requests/12",
      host: "gitlab.example.com",
      repository: "acme/app",
      number: 12,
      relationship: "attached" as const,
      provider: "gitlab",
      provider_display: {
        id: "gitlab",
        display_name: "GitLab",
        request_name: "merge request",
        number_prefix: "!",
      },
    };
    // On GitLab `#12` is an issue; the merge request is `!12`.
    expect(linkedPullRequestUrl(info({ prs: [gitlab] }), "12")).toBeNull();
    const azure = {
      ...gitlab,
      url: "https://dev.azure.example.com/acme/app/_git/app/pullrequest/12",
      provider: "azure_devops",
      provider_display: { ...gitlab.provider_display, id: "azure_devops" },
    };
    expect(linkedPullRequestUrl(info({ prs: [azure] }), "12")).toBeNull();
    // A provider without its display copy can't say what `#N` means there.
    const { provider_display: _display, ...bare } = gitlab;
    expect(linkedPullRequestUrl(info({ prs: [bare] }), "12")).toBeNull();
    const hashed = {
      ...gitlab,
      url: "https://code.example.com/acme/app/pulls/12",
      provider: "forge",
      provider_display: { ...gitlab.provider_display, id: "forge", number_prefix: "#" },
    };
    expect(linkedPullRequestUrl(info({ prs: [hashed] }), "12")).toBe(hashed.url);
    // A GitHub PR with the same number beside a GitLab one is the only `#12`.
    const github = linked("https://github.com/acme/app/pull/12");
    expect(linkedPullRequestUrl(info({ prs: [gitlab, github] }), "12")).toBe(github.url);
  });

  it("links a linked PR on any code host by its stored URL, and nothing that isn't a web URL", () => {
    const enterprise = {
      url: "https://ghe.example.com/acme/app/pull/7",
      host: "ghe.example.com",
      repository: "acme/app",
      number: 7,
      relationship: "attached" as const,
    };
    expect(linkedPullRequestUrl(info({ prs: [enterprise] }), "7")).toBe(enterprise.url);
    const scripted = { ...enterprise, url: "javascript:alert(1)" };
    expect(linkedPullRequestUrl(info({ prs: [scripted] }), "7")).toBeNull();
    expect(linkedPullRequestUrl(info({ prs: [enterprise] }), "07")).toBeNull();
  });
});

describe("pullRequestRefUrl", () => {
  it("links an explicit repo regardless of the workspace's, but only on github.com", () => {
    const ref = { repo: "other/lib", number: "5" };
    expect(pullRequestRefUrl(ref, info())).toBe("https://github.com/other/lib/pull/5");
    expect(pullRequestRefUrl(ref, undefined)).toBeNull();
    const ghe = { name_with_owner: "acme/app", host: "ghe.example.com" };
    expect(pullRequestRefUrl(ref, info({ workspace_repo: ghe }))).toBeNull();
    const gitlab = info({
      provider: "gitlab",
      workspace_repo: { name_with_owner: "acme/app", host: "gitlab.com" },
    });
    expect(pullRequestRefUrl(ref, gitlab)).toBeNull();
  });
});

describe("pullRequestRefUrl after a PR word", () => {
  // Their number ranges: 7302 to 29208, and 5000898 to 20003594.
  const app = linked("https://github.com/acme/app/pull/14604");
  const lib = {
    url: "https://ghe.example.com/other/lib/pull/10001797",
    host: "ghe.example.com",
    repository: "other/lib",
    number: 10001797,
    relationship: "attached" as const,
  };
  const word = (number: string) => ({ repo: null, number, afterWord: true });

  it("links a PR word's number to the one linked repo whose numbers it falls near", () => {
    const session = info({ prs: [app, lib] });
    expect(pullRequestRefUrl(word("10010284"), session)).toBe(
      "https://ghe.example.com/other/lib/pull/10010284",
    );
    expect(pullRequestRefUrl(word("15000"), session)).toBe(
      "https://github.com/acme/app/pull/15000",
    );
    expect(pullRequestRefUrl(word("2024"), session)).toBeNull();
    expect(pullRequestRefUrl(word("6000000"), info({ prs: [app] }))).toBeNull();
    // `#15000` still links only a PR the session links.
    expect(pullRequestRefUrl({ repo: null, number: "15000" }, session)).toBeNull();
    expect(pullRequestRefUrl(word("15000"), undefined)).toBeNull();
  });

  it("leaves a number two repos' ranges cover as text, unless a linked PR has it", () => {
    const session = info({ prs: [app, linked("https://github.com/other/app/pull/20000")] });
    expect(pullRequestRefUrl(word("15000"), session)).toBeNull();
    expect(pullRequestRefUrl(word("14604"), session)).toBe(app.url);
  });

  it("builds a link only from a stored `/pull/<n>` link, and only for providers that use #N", () => {
    const stored = linked("https://github.com/acme/app/pull/14604/?tab=files");
    expect(pullRequestRefUrl(word("15000"), info({ prs: [stored] }))).toBe(
      "https://github.com/acme/app/pull/15000",
    );
    const forge = {
      ...lib,
      url: "https://code.example.com/acme/app/pulls/14604",
      host: "code.example.com",
      number: 14604,
    };
    expect(pullRequestRefUrl(word("15000"), info({ prs: [forge] }))).toBeNull();
    // A repo whose links can't be built from still makes the number ambiguous.
    expect(pullRequestRefUrl(word("15000"), info({ prs: [app, forge] }))).toBeNull();
    // A linked PR whose number isn't the one its link ends in gives no pattern.
    const mismatched = { ...app, url: "https://github.com/acme/app/pull/14605" };
    expect(pullRequestRefUrl(word("15000"), info({ prs: [mismatched] }))).toBeNull();
  });

  it("covers half the lowest to twice the highest linked number, exactly", () => {
    const session = info({ prs: [linked("https://github.com/acme/app/pull/101")] });
    expect(pullRequestRefUrl(word("50"), session)).toBeNull();
    expect(pullRequestRefUrl(word("51"), session)).toBe("https://github.com/acme/app/pull/51");
    expect(pullRequestRefUrl(word("202"), session)).toBe("https://github.com/acme/app/pull/202");
    expect(pullRequestRefUrl(word("203"), session)).toBeNull();
  });

  it("counts one repo once, whatever its links' scheme or subpage", () => {
    const session = info({
      prs: [
        linked("https://github.com/acme/app/pull/14000"),
        {
          ...linked("https://github.com/acme/app/pull/14604/files"),
          url: "http://github.com/acme/app/pull/14604/files",
        },
      ],
    });
    expect(pullRequestRefUrl(word("15000"), session)).toBe(
      "https://github.com/acme/app/pull/15000",
    );
  });

  it("weighs PRs of every provider, but builds a link only for one that writes #N", () => {
    const display = (id: string) => ({
      id,
      display_name: id,
      request_name: "pull request",
      number_prefix: "!",
    });
    const azure = {
      url: "https://dev.azure.example.com/acme/proj/_git/app/pullrequest/14700",
      host: "dev.azure.example.com",
      repository: "acme/proj/app",
      number: 14700,
      relationship: "attached" as const,
      provider: "azure_devops",
      provider_display: display("azure_devops"),
    };
    const withAzure = info({ prs: [app, azure] });
    // The word names a pull request, so the session's own PR 14700 is meant.
    expect(pullRequestRefUrl(word("14700"), withAzure)).toBe(azure.url);
    expect(pullRequestRefUrl(word("15000"), withAzure)).toBeNull();
    // On that provider `#14700` is a work item.
    expect(pullRequestRefUrl({ repo: null, number: "14700" }, withAzure)).toBeNull();
    const gitlab = {
      ...azure,
      url: "https://gitlab.example.com/acme/app/-/merge_requests/14700",
      host: "gitlab.example.com",
      repository: "acme/app",
      provider: "gitlab",
      provider_display: display("gitlab"),
    };
    expect(pullRequestRefUrl(word("15000"), info({ prs: [app, gitlab] }))).toBeNull();
    // Shaped like a GitHub link, but its provider's PR numbers aren't written `#N`.
    const hashless = { ...gitlab, url: "https://gitlab.example.com/acme/app/pull/14700" };
    expect(pullRequestRefUrl(word("15000"), info({ prs: [hashless] }))).toBeNull();
  });
});
