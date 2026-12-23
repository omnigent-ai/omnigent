// Parks PR references (`#1234`, `owner/repo#12`, `PR 1234`) on fragment links that the anchor
// override resolves once session info loads; Streamdown won't re-parse a settled message.

import type { PullRequestAssociation, PullRequestInfo } from "@/hooks/usePullRequests";
import { canonicalPullRequestUrl, pullRequestKey } from "@/lib/pullRequestReference";

/**
 * Href prefix of a parked reference, then `1234`, `pr-1234` or `owner/repo/12`. The per-load
 * nonce keeps a hand-written `#omnigent-pr-…` link, on any surface, from resolving.
 */
export const PULL_REQUEST_REF_HREF_PREFIX = `#omnigent-pr-${Math.random().toString(36).slice(2, 10)}-`;

export interface PullRequestRef {
  /** `owner/repo` written with the number, or null for a bare `#1234`. */
  repo: string | null;
  number: string;
  /** Written as `PR 1234`, without `#`; it may also resolve by its repo's number range. */
  afterWord?: boolean;
}

// Unicode letters, digits and marks on either side block a reference, as does an
// extension (`#4242.md`); Han, kana and Hangul may border one outside a path segment.
// A captured prefix replaces lookbehind for Safari < 16.4.
const UNSPACED_SCRIPT = "\\p{scx=Han}\\p{scx=Hiragana}\\p{scx=Katakana}\\p{scx=Hangul}";
// Reference boundaries inspect up to two characters beyond the number.
const REFERENCE_LOOKAHEAD_CHARACTERS = 2;
// `PR 12`, `pull requests 12, 34 and 56`, within one line. A number after the word must
// stand alone: `PR 1.5`, `PR 1,234`, `PR 12/7` and `PR 12-3` stay text.
const WORD_NUMBER_END = `(?!(?![${UNSPACED_SCRIPT}])[\\p{L}\\p{N}\\p{M}_]|#|[.,:/\\\\\u2013\u2014-][\\p{L}\\p{N}\\p{M}_])`;
const WORD_GAP = "[ \\t]+";
const WORD_LIST_SEPARATOR = `(?:[ \\t]*,[ \\t]*(?:(?:and|&)${WORD_GAP})?|${WORD_GAP}(?:and|&)${WORD_GAP})`;
// Spelled out per letter: the `i` flag with `u` would also fold `ſ` into `s`.
const caseless = (word: string) =>
  word.replace(/[a-z]/g, (letter) => `[${letter.toUpperCase()}${letter}]`);
export const PULL_REQUEST_REF = new RegExp(
  `(^|[^\\p{L}\\p{N}\\p{M}_&/#.-]|[${UNSPACED_SCRIPT}])(?:` +
    "(?:([A-Za-z0-9][A-Za-z0-9_-]{0,38})\\/([A-Za-z0-9._-]{1,100}))?#(\\d+)" +
    `(?!(?![${UNSPACED_SCRIPT}])[\\p{L}\\p{N}\\p{M}_]|\\.[\\p{L}\\p{N}])` +
    `|(?:${caseless("pr")}|${caseless("pull")}${WORD_GAP}${caseless("request")})(${caseless("s")})?` +
    `${WORD_GAP}(\\d+)${WORD_NUMBER_END}((?:${WORD_LIST_SEPARATOR}\\d+${WORD_NUMBER_END})*))`,
  "gu",
);
// Skips the scan only for text with no `#`, `pr` or `pull` anywhere in it.
const MAY_HOLD_REF = /#|pr|pull/i;
const DIGITS = /\d+/g;
const WORD_REF_HREF = "pr-";
const WORD_REF_HREF_NUMBER = /^pr-(\d+)$/;
const UNSPACED_CHAR = new RegExp(`^[${UNSPACED_SCRIPT}]$`, "u");
const PATH_SEPARATOR = /[/\\]/;
const PULL_REQUEST_NUMBER = /^[1-9]\d{0,9}$/;
// GitHub owners can't end in `-`. A managed user's login adds one `_` and its enterprise's short
// code, as in `name_corp`; nothing tells that from a name like `my_pkg`, which links too.
const GITHUB_OWNER = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?(?:_[A-Za-z0-9]+)?$/;
const GITHUB_REPO = /^[A-Za-z0-9._-]{1,100}$/;
// `docs/setup.md#3` and `assets/logo.png#3` are file paths; an extensionless `src/foo#12`
// still links. This also leaves dotted repos like `vercel/next.js#1` as text; a wrong link
// is worse than none.
const FILE_EXTENSION = /[^.]\.[A-Za-z0-9]+$/;
// Prose (`and/or#1`, `24/7#1`), git refs (`origin/main#1`, `feature/login#1`) and
// paths (`docs/README#1`) that read as `owner/repo`.
const NON_OWNER =
  /^(\d+|origin|upstream|and|or|src|lib|docs?|tests?|feature|fix|bugfix|hotfix|release|chore)$/i;

interface MarkdownNode {
  type: string;
  value?: string;
  url?: string;
  title?: string | null;
  children?: MarkdownNode[];
  position?: { start: { offset?: number }; end: { offset?: number } };
}

// Their text is already a link. Code and raw HTML carry a `value`, not text children.
const LINK_NODE_TYPES = new Set(["link", "linkReference"]);
// Track raw anchor and code-like tags; their text parses as sibling nodes, while an
// HTML block holds its own closers. As in a browser, `<a/>` still opens its element.
const HTML_OPAQUE_TAG = /<(\/?)(a|code|pre|kbd|samp)(?=[\s/>])/gi;

// Tokens of a text node's source, in order. Each `#` of the value is a literal `#`
// or an escaped one; other escapes and references (`&#1234;`) hold no `#`.
const SOURCE_TOKEN =
  /\\#|&#0{0,5}35;|&#[xX]0{0,4}23;|&num;|\\[!-/:-@[-`{-~]|&#\d{1,7};|&#[xX][\dA-Fa-f]{1,6};|#/g;
const ESCAPED_HASH = /^(?:\\#|&#0{0,5}35;|&#[xX]0{0,4}23;|&num;)$/;

export interface PullRequestRefOptions {
  /** Repository-shaped references are checked against an explicit allowlist by the caller. */
  allowRepositoryPaths?: boolean;
  /** Source offset where the server may have cut a reference short. */
  incompleteAt?: number;
  /** Trusted mentions take precedence over references within their text ranges. */
  protectedRanges?: (text: string) => readonly { start: number; end: number }[];
}

/** Remark plugin parking every pull request reference in a text node on a fragment link. */
export function remarkPullRequestRefs(options: PullRequestRefOptions = {}) {
  return (tree: MarkdownNode, file?: { value?: unknown }) =>
    linkifyChildren(tree, typeof file?.value === "string" ? file.value : undefined, options);
}

/**
 * Per `#` in a text node's value, whether its author escaped it. Null without a
 * source file, as when the plugin runs on a tree it didn't parse.
 */
function escapedHashes(node: MarkdownNode, source: string | undefined): boolean[] | null {
  if (source === undefined) return null;
  const hashes = (node.value?.split("#").length ?? 1) - 1;
  const start = node.position?.start.offset;
  const end = node.position?.end.offset;
  const raw = start === undefined || end === undefined ? null : source.slice(start, end);
  if (raw === node.value) return null;
  const escaped: boolean[] = [];
  for (const [token] of raw?.matchAll(SOURCE_TOKEN) ?? []) {
    if (token === "#") escaped.push(false);
    else if (ESCAPED_HASH.test(token)) escaped.push(true);
  }
  // A node the source can't place, or that this pass misreads, stays text.
  return raw !== null && escaped.length === hashes
    ? escaped
    : Array.from({ length: hashes }, () => true);
}

function linkifyChildren(
  node: MarkdownNode,
  source: string | undefined,
  options: PullRequestRefOptions,
): void {
  if (!node.children || LINK_NODE_TYPES.has(node.type)) return;
  const openOpaqueTags = new Map<string, number>();
  node.children = node.children.flatMap((child) => {
    if (child.type === "html" && typeof child.value === "string") {
      for (const [, closing, tagName] of child.value.matchAll(HTML_OPAQUE_TAG)) {
        const name = tagName.toLowerCase();
        const open = openOpaqueTags.get(name) ?? 0;
        openOpaqueTags.set(name, closing ? Math.max(0, open - 1) : open + 1);
      }
      return [child];
    }
    if ([...openOpaqueTags.values()].some((open) => open > 0)) return [child];
    if (child.type === "text" && typeof child.value === "string") {
      const end = child.position?.end.offset;
      const incompleteAt = options.incompleteAt;
      return splitPullRequestRefs(child.value, escapedHashes(child, source), {
        ...options,
        incompleteAt:
          end !== undefined &&
          incompleteAt !== undefined &&
          end >= incompleteAt - REFERENCE_LOOKAHEAD_CHARACTERS
            ? child.value.length - (end - incompleteAt)
            : undefined,
      });
    }
    linkifyChildren(child, source, options);
    return [child];
  });
}

/**
 * Splits `text` into text and parked-link nodes; a single text node when nothing matches.
 * `escaped` flags each `#` of `text` the author escaped, which starts no reference.
 */
export function splitPullRequestRefs(
  text: string,
  escaped: readonly boolean[] | null = null,
  options: PullRequestRefOptions = {},
): MarkdownNode[] {
  if (!MAY_HOLD_REF.test(text)) return [{ type: "text", value: text }];
  const nodes: MarkdownNode[] = [];
  const protectedRanges = options.protectedRanges?.(text) ?? [];
  let last = 0;
  // `#`s before `scanned`; matches only move forward, so counting stays one pass.
  let hashesBefore = 0;
  let scanned = 0;
  const park = (start: number, value: string, href: string) => {
    if (protectedRanges.some((range) => start < range.end && start + value.length > range.start)) {
      return;
    }
    if (
      options.incompleteAt !== undefined &&
      start + value.length >= options.incompleteAt - REFERENCE_LOOKAHEAD_CHARACTERS
    ) {
      return;
    }
    if (start > last) nodes.push({ type: "text", value: text.slice(last, start) });
    nodes.push({
      type: "link",
      url: `${PULL_REQUEST_REF_HREF_PREFIX}${href}`,
      title: null,
      children: [{ type: "text", value }],
    });
    last = start + value.length;
  };
  for (const match of text.matchAll(PULL_REQUEST_REF)) {
    const [whole, prefix, owner, repo, hashNumber, plural, wordNumber, list] = match;
    if (wordNumber !== undefined) {
      if (followsPathSegment(text, match.index, prefix)) continue;
      // Only a plural word starts a list, so the year in `PR 12, 2024` stays text.
      const listStart = match.index + whole.length - list.length;
      const numbers: [number, string][] = [[listStart - wordNumber.length, wordNumber]];
      if (plural !== undefined) {
        for (const listed of list.matchAll(DIGITS)) {
          numbers.push([listStart + listed.index, listed[0]]);
        }
      }
      for (const [start, number] of numbers) {
        if (PULL_REQUEST_NUMBER.test(number)) park(start, number, `${WORD_REF_HREF}${number}`);
      }
      continue;
    }
    const number = hashNumber;
    const token = whole.slice(prefix.length);
    const start = match.index + prefix.length;
    const explicit = owner !== undefined;
    const valid = explicit
      ? PULL_REQUEST_NUMBER.test(number) &&
        isGitHubRepo(`${owner}/${repo}`) &&
        (options.allowRepositoryPaths || (!FILE_EXTENSION.test(repo) && !NON_OWNER.test(owner)))
      : PULL_REQUEST_NUMBER.test(number);
    if (!valid || followsPathSegment(text, match.index, prefix)) continue;
    if (escaped) {
      const hash = start + token.indexOf("#");
      for (
        let at = text.indexOf("#", scanned);
        at !== -1 && at < hash;
        at = text.indexOf("#", at + 1)
      ) {
        hashesBefore += 1;
      }
      scanned = hash;
      if (escaped[hashesBefore]) continue;
    }
    park(start, token, `${explicit ? `${owner}/${repo}/` : ""}${number}`);
  }
  if (last < text.length || nodes.length === 0) {
    nodes.push({ type: "text", value: text.slice(last) });
  }
  return nodes;
}

/** Whether an unspaced-script `prefix` at `index` ends a run that follows a path separator. */
function followsPathSegment(text: string, index: number, prefix: string): boolean {
  if (!UNSPACED_CHAR.test(prefix)) return false;
  let start = index;
  for (;;) {
    // Step back a whole code point, so a supplementary character (`𠀀`) continues the run.
    const low = text.charCodeAt(start - 1);
    const width = low >= 0xdc00 && low <= 0xdfff && start >= 2 ? 2 : 1;
    const previous = text.slice(start - width, start);
    if (start === 0 || !UNSPACED_CHAR.test(previous)) {
      return PATH_SEPARATOR.test(previous);
    }
    start -= width;
  }
}

/** The reference a parked href names, or null for any other href. */
export function parsePullRequestRefHref(href: string | undefined): PullRequestRef | null {
  if (!href?.startsWith(PULL_REQUEST_REF_HREF_PREFIX)) return null;
  const rest = href.slice(PULL_REQUEST_REF_HREF_PREFIX.length);
  if (PULL_REQUEST_NUMBER.test(rest)) return { repo: null, number: rest };
  const word = rest.match(WORD_REF_HREF_NUMBER);
  // `pr-team/app/12` is an explicit reference to the `pr-team` owner.
  if (word) {
    return PULL_REQUEST_NUMBER.test(word[1])
      ? { repo: null, number: word[1], afterWord: true }
      : null;
  }
  const explicit = rest.match(/^([^/]+\/[^/]+)\/(\d+)$/);
  if (!explicit || !PULL_REQUEST_NUMBER.test(explicit[2]) || !isGitHubRepo(explicit[1])) {
    return null;
  }
  return { repo: explicit[1], number: explicit[2] };
}

function isGitHubRepo(nameWithOwner: string): boolean {
  const [owner, repo, ...extra] = nameWithOwner.split("/");
  return (
    extra.length === 0 &&
    GITHUB_OWNER.test(owner) &&
    repo !== undefined &&
    GITHUB_REPO.test(repo) &&
    repo !== "." &&
    repo !== ".."
  );
}

function isGitHubWorkspace(info: PullRequestInfo | undefined): boolean {
  return info?.workspace_repo?.host === "github.com";
}

/**
 * The one PR the session links with `number`, by its stored URL; null when none does or when
 * PRs in two repos share it, so a guess never names the wrong repo.
 */
export function linkedPullRequestUrl(
  info: PullRequestInfo | undefined,
  number: string,
  anyProvider = false,
): string | null {
  if (!PULL_REQUEST_NUMBER.test(number)) return null;
  const urls = new Map<string, string>();
  for (const pr of info?.prs ?? []) {
    if (pr.number !== Number(number) || !isWebUrl(pr.url)) continue;
    if (!anyProvider && !numbersWithHash(pr)) continue;
    // One PR however its link is stored: case, a trailing slash, a query or a fragment.
    const key = pullRequestKey(pr.url);
    if (!urls.has(key)) urls.set(key, pr.url);
  }
  return urls.size === 1 ? [...urls.values()][0]! : null;
}

/**
 * Whether `#N` names this PR on its provider. GitHub's does; on GitLab and Azure DevOps `#N`
 * is an issue or work item and a merge or pull request is `!N`.
 */
function numbersWithHash(pr: PullRequestAssociation): boolean {
  if (!pr.provider || pr.provider === "github") return true;
  return pr.provider_display?.id === pr.provider && pr.provider_display.number_prefix === "#";
}

function isWebUrl(value: string): boolean {
  try {
    const url = new URL(value);
    return url.protocol === "https:" || url.protocol === "http:";
  } catch {
    return false;
  }
}

const TRAILING_NUMBER = /\/(\d+)$/;
const PULL_PATH = /^\/([^/]+)\/([^/]+)\/pull\/(\d+)(?:\/.*)?$/;

/**
 * For a number no linked PR has: the one linked repo whose PR numbers it falls near,
 * from half the lowest to twice the highest. PRs of every provider weigh in, but only a
 * repo whose provider writes `#N` and whose links are `…/owner/repo/pull/<n>` gets a link.
 */
function nearbyPullRequestUrl(info: PullRequestInfo | undefined, number: string): string | null {
  if (!PULL_REQUEST_NUMBER.test(number)) return null;
  const repos = new Map<string, { min: number; max: number; base: string | null }>();
  for (const pr of info?.prs ?? []) {
    if (!isWebUrl(pr.url)) continue;
    const url = new URL(pr.url);
    const pull = url.pathname.match(PULL_PATH);
    // Links without a /pull/<n> shape count as separate repos, so they only add ambiguity.
    const canonical = canonicalPullRequestUrl(pr.url).replace(/^[a-z]+:/, "");
    const key = pull
      ? `${url.host}/${pull[1]}/${pull[2]}`.toLowerCase()
      : canonical.replace(TRAILING_NUMBER, "").toLowerCase();
    const base =
      pull && Number(pull[3]) === pr.number && numbersWithHash(pr)
        ? `${url.protocol}//${url.host}/${pull[1]}/${pull[2]}/pull/`
        : null;
    const repo = repos.get(key);
    if (repo) {
      repo.min = Math.min(repo.min, pr.number);
      repo.max = Math.max(repo.max, pr.number);
      repo.base ??= base;
    } else {
      repos.set(key, { min: pr.number, max: pr.number, base });
    }
  }
  const wanted = Number(number);
  const near = [...repos.values()].filter(({ min, max }) => wanted * 2 >= min && wanted <= max * 2);
  return near.length === 1 && near[0]!.base !== null ? `${near[0]!.base}${number}` : null;
}

/** Where `ref` links in this session, or null when it should stay text. */
export function pullRequestRefUrl(
  ref: PullRequestRef,
  info: PullRequestInfo | undefined,
): string | null {
  // A bare `#1234` names a PR only through the session's own links; it could be any repo's.
  // `PR 1234` says it's a pull request, so it may name one any provider numbers.
  if (ref.repo === null && ref.afterWord) {
    return linkedPullRequestUrl(info, ref.number, true) ?? nearbyPullRequestUrl(info, ref.number);
  }
  if (ref.repo === null) return linkedPullRequestUrl(info, ref.number);
  if (!isGitHubWorkspace(info)) return null;
  return gitHubPullRequestUrl(ref.repo, ref.number);
}

/** `https://github.com/<owner>/<repo>/pull/<n>`, or null unless every part is well-formed. */
export function gitHubPullRequestUrl(nameWithOwner: string, number: string): string | null {
  if (!isGitHubRepo(nameWithOwner) || !PULL_REQUEST_NUMBER.test(number)) return null;
  const path = `/${nameWithOwner}/pull/${number}`;
  try {
    const url = new URL(`https://github.com${path}`);
    const exact =
      url.protocol === "https:" &&
      url.host === "github.com" &&
      url.pathname === path &&
      !url.search &&
      !url.hash;
    return exact ? url.href : null;
  } catch {
    return null;
  }
}
