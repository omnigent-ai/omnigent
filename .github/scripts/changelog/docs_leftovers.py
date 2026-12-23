#!/usr/bin/env python3
"""Sweep doc-sync PRs left on published X.Y-docs branches (docs-leftovers.yml).

doc-sync opens each site PR against the X.Y-docs staging branch of the
release in development. publish-changelog merges that branch into main when
the release ships. A doc-sync PR still open at that point targets a branch
that will never reach the live site again, and nothing else closes it.

For each open doc-sync PR whose base is a published X.Y-docs branch (X.Y is
older than the version in development and the branch has no commits that
main lacks), decide in this order:

  held      The site PR has the `docs-held` label, or the product PR it
            documents has `docs-on-flag`. Left alone.
  on-main   At least ON_MAIN_SHARE of its substantive added lines are already
            in main's docs. Closed with a comment naming where they are.
  retarget  Every file it changes still exists on main (every new file's
            folder too) and it merges into main without conflicts. Its base
            becomes main and it gets `docs-retargeted`.
  leftover  Anything else. It gets `docs-leftover` and a comment asking for a
            redraft.

Dry run by default: prints the decisions and changes nothing. --apply acts.
A PR already labeled `docs-leftover` is skipped, so repeated runs comment
once. Standard library only; reads GitHub through the gh CLI and main
through a local checkout of the site (--site-dir).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

MARKER = "<!-- docs-leftovers -->"
DOC_SYNC_MARKER = "<!-- doc-sync -->"
BOT_LOGINS = {"app/omnigent-ci", "omnigent-ci[bot]", "omnigent-ci"}
HEAD_RE = re.compile(r"^auto/docs/pr-(\d+)$")
DOCS_BRANCH_RE = re.compile(r"^(\d+)\.(\d+)-docs$")
VERSION_RE = re.compile(r'VERSION\s*=\s*["\']([0-9]+)\.([0-9]+)\.([0-9]+)')

HELD_LABEL = "docs-held"
ON_FLAG_LABEL = "docs-on-flag"
RETARGETED_LABEL = "docs-retargeted"
LEFTOVER_LABEL = "docs-leftover"
LABELS = {
    HELD_LABEL: ("BFD4F2", "Docs held back on purpose; the leftover sweep leaves it open"),
    RETARGETED_LABEL: ("C5DEF5", "Moved from a published X.Y-docs branch to main"),
    LEFTOVER_LABEL: ("D93F0B", "Left on a published X.Y-docs branch; needs a redraft"),
}

ON_MAIN_SHARE = 0.9
# A line counts toward the on-main share only if it carries real text:
# at least this many letters or digits. Fences, table rules, closing tags
# and short list markers don't say whether the content landed.
MIN_ALNUM = 15
# Main's docs text: what the site renders as docs, not release posts or
# generated output.
CORPUS_DIRS = ("app/docs/", "components/", "lib/")
CORPUS_EXTS = (".mdx", ".md", ".js", ".jsx", ".ts", ".tsx", ".json")


# --- pure logic ------------------------------------------------------------


def dev_minor(version_py: str) -> tuple[int, int]:
    """(major, minor) of the version in development, as doc-sync derives it."""
    m = VERSION_RE.search(version_py)
    if not m:
        raise ValueError("could not parse X.Y.Z from omnigent/version.py")
    return int(m.group(1)), int(m.group(2))


def docs_branch_version(branch: str) -> tuple[int, int] | None:
    m = DOCS_BRANCH_RE.match(branch)
    return (int(m.group(1)), int(m.group(2))) if m else None


def is_published(branch: str, current: tuple[int, int], ahead_by: int) -> bool:
    """An older X.Y-docs branch whose every commit is already on main."""
    ver = docs_branch_version(branch)
    return ver is not None and ver < current and ahead_by == 0


def product_pr(head: str) -> int | None:
    m = HEAD_RE.match(head)
    return int(m.group(1)) if m else None


def is_doc_sync_pr(pr: dict) -> bool:
    author = (pr.get("author") or {}).get("login", "")
    return (
        author in BOT_LOGINS
        and product_pr(pr.get("headRefName", "")) is not None
        and (pr.get("body") or "").lstrip().startswith(DOC_SYNC_MARKER)
    )


def normalize(line: str) -> str:
    return " ".join(line.split())


def added_lines(patch: str) -> list[str]:
    """Substantive added lines of one file's unified-diff patch, normalized."""
    out = []
    for raw in patch.splitlines():
        if not raw.startswith("+") or raw.startswith("+++"):
            continue
        text = normalize(raw[1:])
        if text.startswith(("import ", "export ")):
            continue
        if sum(c.isalnum() for c in text) >= MIN_ALNUM:
            out.append(text)
    return out


def corpus_hits(lines: list[str], corpus: dict[str, str]) -> tuple[int, dict[str, int]]:
    """How many lines appear in main's docs, and in which files."""
    joined = "\n".join(corpus.values())
    hits = 0
    where: dict[str, int] = {}
    for line in lines:
        if line not in joined:
            continue
        hits += 1
        for path, text in corpus.items():
            if line in text:
                where[path] = where.get(path, 0) + 1
                break
    return hits, where


@dataclass
class Facts:
    number: int
    base: str
    product_pr: int
    labels: list[str]
    product_labels: list[str]
    lines: int = 0
    hits: int = 0
    where: dict[str, int] = field(default_factory=dict)
    missing_on_main: list[str] = field(default_factory=list)
    merges_cleanly: bool = False


@dataclass
class Decision:
    number: int
    base: str
    action: str  # held | on-main | retarget | leftover | skip
    reason: str


def decide(f: Facts) -> Decision:
    def d(action: str, reason: str) -> Decision:
        return Decision(f.number, f.base, action, reason)

    if HELD_LABEL in f.labels:
        return d("held", f"site PR is labeled {HELD_LABEL}")
    if ON_FLAG_LABEL in f.product_labels:
        return d("held", f"product PR #{f.product_pr} is labeled {ON_FLAG_LABEL}")
    if LEFTOVER_LABEL in f.labels:
        return d("skip", f"already labeled {LEFTOVER_LABEL}")
    if f.lines and f.hits / f.lines >= ON_MAIN_SHARE:
        return d("on-main", f"{f.hits} of {f.lines} added lines are on main")
    if f.missing_on_main:
        shown = ", ".join(f.missing_on_main[:3])
        more = f" and {len(f.missing_on_main) - 3} more" if len(f.missing_on_main) > 3 else ""
        return d("leftover", f"not on main: {shown}{more}")
    if not f.merges_cleanly:
        return d("leftover", "conflicts with main")
    return d("retarget", "files still exist on main and it merges cleanly")


def missing_paths(files: list[dict], exists) -> list[str]:
    """Paths the PR touches that main no longer has.

    Changed, removed and renamed-from files must exist on main. A new file's
    folder must exist, so a page added under a section that moved is caught.
    """
    missing = []
    for f in files:
        status = f.get("status")
        name = f["filename"]
        if status == "added":
            parent = name.rsplit("/", 1)[0] if "/" in name else ""
            # app/docs/x/new-page/page.mdx: the section is app/docs/x.
            if name.endswith("/page.mdx") and "/" in parent:
                parent = parent.rsplit("/", 1)[0]
            if parent and not exists(parent):
                missing.append(name)
        else:
            old = f.get("previous_filename") or name
            if not exists(old):
                missing.append(old)
    return missing


def comment_body(dec: Decision, facts: Facts, product_repo: str) -> str:
    branch = f"`{dec.base}`"
    source = f"{product_repo}#{facts.product_pr}"
    if dec.action == "on-main":
        top = sorted(facts.where.items(), key=lambda kv: -kv[1])[:5]
        places = "\n".join(f"- `{p}`" for p, _ in top)
        return (
            f"{MARKER}\nClosing: the docs in this PR are already on the live site. "
            f"{facts.hits} of its {facts.lines} added lines are on `main`, mostly in:\n\n"
            f"{places}\n\n"
            f"{branch} has been published to `main`, so this PR can't reach the site "
            "from there. The branch is kept: reopen the PR if something in it is still "
            "missing."
        )
    if dec.action == "retarget":
        return (
            f"{MARKER}\nMoved to `main`: {branch} has already been published, and this "
            "PR still merges into `main` without conflicts. Before merging, check it "
            "against the current docs, since pages may have changed since it was drafted."
        )
    return (
        f"{MARKER}\nThis PR targets {branch}, which has already been published to "
        f"`main`, so it can't reach the live site from there. It can't move to `main` "
        f"as it is ({dec.reason}). To redraft it, close this PR and run doc-sync for "
        f"{source}: it opens a new PR against the current docs branch. If the docs "
        "aren't needed any more, close it."
    )


def summary_table(decisions: list[Decision], skipped: list[str], apply: bool) -> str:
    mode = "Applied" if apply else "Dry run, nothing changed"
    rows = [
        f"## Docs leftovers: {len(decisions)} PR(s) on published docs branches ({mode})",
        "",
    ]
    if decisions:
        rows += ["| PR | Base | Decision | Why |", "| --- | --- | --- | --- |"]
        rows += [f"| #{d.number} | {d.base} | {d.action} | {d.reason} |" for d in decisions]
    if skipped:
        rows += ["", "Branches not published yet (left alone): " + ", ".join(skipped)]
    return "\n".join(rows) + "\n"


# --- GitHub and git IO -------------------------------------------------------


def run(
    args: list[str], cwd: Path | None = None, check: bool = True
) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, check=check, text=True, capture_output=True)


def gh_json(args: list[str]):
    return json.loads(run(["gh", *args]).stdout or "null")


def gh_pages(path: str) -> list:
    """All items of a paginated REST list endpoint."""
    items, page = [], 1
    while True:
        sep = "&" if "?" in path else "?"
        batch = gh_json(["api", f"{path}{sep}per_page=100&page={page}"])
        items += batch
        if len(batch) < 100:
            return items
        page += 1


def load_corpus(site: Path, ref: str) -> dict[str, str]:
    names = run(["git", "ls-tree", "-r", "--name-only", ref], cwd=site).stdout.splitlines()
    corpus = {}
    for name in names:
        if name.startswith(CORPUS_DIRS) and name.endswith(CORPUS_EXTS):
            text = run(["git", "show", f"{ref}:{name}"], cwd=site).stdout
            corpus[name] = "\n".join(normalize(line) for line in text.splitlines())
    return corpus


def path_exists(site: Path, ref: str):
    tree = set()
    for name in run(["git", "ls-tree", "-r", "--name-only", ref], cwd=site).stdout.splitlines():
        tree.add(name)
        parts = name.split("/")
        for i in range(1, len(parts)):
            tree.add("/".join(parts[:i]))
    return tree.__contains__


def fetch_heads(site: Path, numbers: list[int]) -> None:
    """Fetch the PRs' heads in one go, to refs/docs-leftovers/<n>."""
    if numbers:
        specs = [f"+refs/pull/{n}/head:refs/docs-leftovers/{n}" for n in numbers]
        run(["git", "fetch", "--quiet", "origin", *specs], cwd=site)


def merges_cleanly(site: Path, ref: str, number: int) -> bool:
    local = f"refs/docs-leftovers/{number}"
    res = run(["git", "merge-tree", "--write-tree", ref, local], cwd=site, check=False)
    return res.returncode == 0


def gather(args) -> tuple[list[tuple[Decision, Facts]], list[str]]:
    current = dev_minor(Path(args.version_file).read_text())
    prs = gh_json(
        [
            "pr",
            "list",
            "--repo",
            args.site_repo,
            "--state",
            "open",
            "--limit",
            "1000",
            "--json",
            "number,headRefName,baseRefName,labels,author,body",
        ]
    )
    prs = [p for p in prs if is_doc_sync_pr(p) and docs_branch_version(p["baseRefName"])]
    if args.docs_branch:
        prs = [p for p in prs if p["baseRefName"] == args.docs_branch]

    published, unpublished = set(), []
    for base in sorted({p["baseRefName"] for p in prs}):
        cmp = gh_json(["api", f"repos/{args.site_repo}/compare/{args.main_branch}...{base}"])
        if is_published(base, current, cmp["ahead_by"]):
            published.add(base)
        else:
            unpublished.append(base)

    site = Path(args.site_dir)
    ref = args.main_ref
    corpus = load_corpus(site, ref)
    exists = path_exists(site, ref)
    out = []
    for p in sorted(prs, key=lambda p: p["number"]):
        if p["baseRefName"] not in published:
            continue
        n = p["number"]
        source = product_pr(p["headRefName"])
        product_labels = [
            lab["name"]
            for lab in gh_json(
                ["pr", "view", str(source), "--repo", args.product_repo, "--json", "labels"]
            )["labels"]
        ]
        facts = Facts(
            number=n,
            base=p["baseRefName"],
            product_pr=source,
            labels=[lab["name"] for lab in p["labels"]],
            product_labels=product_labels,
        )
        dec = decide(facts)
        if dec.action not in ("held", "skip"):
            files = gh_pages(f"repos/{args.site_repo}/pulls/{n}/files")
            lines = [line for f in files for line in added_lines(f.get("patch") or "")]
            facts.lines = len(lines)
            facts.hits, facts.where = corpus_hits(lines, corpus)
            facts.missing_on_main = missing_paths(files, exists)
            dec = decide(facts)
        out.append((dec, facts))

    # Only PRs that could still move to main need the test merge.
    candidates = [f for d, f in out if d.action == "leftover" and not f.missing_on_main]
    fetch_heads(site, [f.number for f in candidates])
    for f in candidates:
        f.merges_cleanly = merges_cleanly(site, ref, f.number)
    return [(decide(f), f) for _, f in out], unpublished


def act(args, dec: Decision, facts: Facts) -> None:
    repo = ["--repo", args.site_repo]
    n = str(dec.number)
    body = comment_body(dec, facts, args.product_repo)
    if dec.action == "on-main":
        run(["gh", "pr", "close", n, *repo, "--comment", body])
    elif dec.action == "retarget":
        run(
            [
                "gh",
                "pr",
                "edit",
                n,
                *repo,
                "--base",
                args.main_branch,
                "--add-label",
                RETARGETED_LABEL,
            ]
        )
        run(["gh", "pr", "comment", n, *repo, "--body", body])
    elif dec.action == "leftover":
        run(["gh", "pr", "edit", n, *repo, "--add-label", LEFTOVER_LABEL])
        run(["gh", "pr", "comment", n, *repo, "--body", body])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--site-repo", required=True, help="owner/name of the docs site repo")
    ap.add_argument("--product-repo", required=True, help="owner/name of the product repo")
    ap.add_argument("--site-dir", required=True, help="local clone of the site repo")
    ap.add_argument("--main-ref", default="origin/main", help="ref of main in --site-dir")
    ap.add_argument("--main-branch", default="main")
    ap.add_argument("--version-file", default="omnigent/version.py")
    ap.add_argument("--docs-branch", default="", help="only sweep this X.Y-docs branch")
    ap.add_argument("--apply", action="store_true", help="act; default is a dry run")
    ap.add_argument("--summary", type=Path, help="append the Markdown summary here")
    ap.add_argument("--json-out", type=Path, help="write the decisions as JSON")
    args = ap.parse_args(argv)

    results, unpublished = gather(args)
    decisions = [d for d, _ in results]
    if args.apply:
        for label, (color, desc) in LABELS.items():
            run(
                [
                    "gh",
                    "label",
                    "create",
                    label,
                    "--repo",
                    args.site_repo,
                    "--color",
                    color,
                    "--description",
                    desc,
                ],
                check=False,
            )
        for dec, facts in results:
            act(args, dec, facts)

    table = summary_table(decisions, unpublished, args.apply)
    print(table)
    if args.summary:
        with args.summary.open("a") as fh:
            fh.write(table)
    if args.json_out:
        args.json_out.write_text(
            json.dumps([{**asdict(d), "facts": asdict(f)} for d, f in results], indent=2) + "\n"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
