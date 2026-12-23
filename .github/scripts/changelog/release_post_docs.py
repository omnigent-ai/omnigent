#!/usr/bin/env python3
"""Docs links for the release post (publish-changelog.yml).

Three subcommands, all standard library only so they run on a bare runner:

  flags   Snapshot the release flags: key -> on by default, description. Reads
          omnigent/server/feature_flags.py directly (no package install), so
          `follows` is resolved by the module itself.
  index   Index the site's docs pages and their section ids, for the
          release-post formatter to link features to. Section ids follow the
          site's own rule (omnigent-site lib/heading-ids.mjs): every heading
          depth, Markdown and JSX <h1>..<h6>, literal id="..." attributes
          reserved first, repeats get -1, -2, ... suffixes.
  check   After the formatter runs: find each feature section's docs link,
          list the sections that have none (or link a URL not in the index),
          cross-check release flags, and write the per-release feature data
          file (app/releases/<version>/features.json) that the site's Feature
          Index and llms.txt read.
"""

from __future__ import annotations

import argparse
import html
import importlib.util
import json
import re
import sys
from pathlib import Path

# --- Release flags -----------------------------------------------------------


def snapshot_flags(feature_flags_py: Path) -> dict[str, dict]:
    spec = importlib.util.spec_from_file_location("_omnigent_feature_flags", feature_flags_py)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {feature_flags_py}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look the module up by name
    spec.loader.exec_module(mod)
    flags = mod.resolve_feature_flags({})
    return {
        d.feature.value: {
            "on_by_default": bool(flags.enabled(d.feature)),
            "description": d.description,
        }
        for d in mod.FEATURE_DEFINITIONS
    }


# --- Heading ids (mirror of omnigent-site lib/heading-ids.mjs) ---------------


def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9\s-]", "", text)
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"-+", "-", text)
    return text.strip()


class Slugger:
    def __init__(self) -> None:
        self.used: set[str] = set()

    def reserve(self, id_: str) -> None:
        self.used.add(id_)

    def slug(self, text: str) -> str:
        base = slugify(text)
        if not base:
            return ""
        id_, n = base, 1
        while id_ in self.used:
            id_ = f"{base}-{n}"
            n += 1
        self.used.add(id_)
        return id_


_CODE_SPAN = re.compile(r"(`+)(.+?)\1")
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[((?:[^\[\]]|\[[^\]]*\])*)\]\([^)]*\)")
_EXPR = re.compile(r"\{[^{}]*\}")
_TAG = re.compile(r"</?[A-Za-z][\w.:-]*(?:\s[^<>]*?)?/?>")
_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")
_LITERAL_ID = re.compile(r"""<[A-Za-z][\w.:-]*\s[^<>]*?\bid=(?:"([^"]*)"|'([^']*)')""")
_MD_HEADING = re.compile(r"^\s*(#{1,6})(?:\s+(.*?))?\s*$")
_JSX_HEADING = re.compile(r"<h([1-6])(\s[^<>]*)?>(.*?)</h\1\s*>")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
# An opening <hN ...> with no closing </hN> after it on the same (joined) line.
_OPEN_JSX_HEADING = re.compile(r"<h([1-6])(?:\s[^<>]*)?>(?!.*</h\1\s*>)")


def heading_text(src: str) -> str:
    """The text a reader sees in a heading's Markdown source."""
    src = re.sub(r"\s+#+\s*$", "", src)  # optional closing hashes
    src = re.sub(r"^#+$", "", src)
    out = []
    pos = 0
    for m in _CODE_SPAN.finditer(src):
        out.append(_plain(src[pos : m.start()]))
        out.append(m.group(2).strip() if m.group(2).strip() else m.group(2))
        pos = m.end()
    out.append(_plain(src[pos:]))
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _plain(s: str) -> str:
    escaped: list[str] = []

    def keep(m: re.Match) -> str:
        escaped.append(m.group(1))
        return f"\x00{len(escaped) - 1}\x00"

    s = _ESCAPE.sub(keep, s)
    s = _IMAGE.sub("", s)
    while True:
        t = _LINK.sub(r"\1", s)
        if t == s:
            break
        s = t
    s = _EXPR.sub("", s)
    s = _TAG.sub("", s)
    s = s.replace("**", "").replace("__", "").replace("*", "")
    s = re.sub(r"(?<!\w)_|_(?!\w)", "", s)
    s = html.unescape(s)
    return re.sub(r"\x00(\d+)\x00", lambda m: escaped[int(m.group(1))], s)


def collect_headings(source: str) -> tuple[list[tuple[int, str, str]], set[str]]:
    """Return ([(depth, text, id)], every id the page renders) for one MDX page."""
    found: list[tuple[int, str, str | None]] = []
    explicit: list[str] = []
    fence: str | None = None
    pending = ""  # a JSX <hN> heading whose closing tag is on a later line
    for line in source.splitlines():
        if pending:
            pending += " " + line.strip()
            if not _OPEN_JSX_HEADING.search(pending):
                line, pending = pending, ""
            else:
                continue
        elif (
            not _FENCE.match(line)
            and fence is None
            and _OPEN_JSX_HEADING.search(_CODE_SPAN.sub("", line))
        ):
            pending = line
            continue
        fm = _FENCE.match(line)
        if fence:
            if fm and fm.group(1)[0] == fence[0] and len(fm.group(1)) >= len(fence):
                fence = None
            continue
        if fm:
            fence = fm.group(1)
            continue
        scan = _CODE_SPAN.sub("", line)
        for m in _LITERAL_ID.finditer(scan):
            explicit.append(m.group(1) if m.group(1) is not None else m.group(2))
        m = _MD_HEADING.match(line)
        if m and not line.startswith("    "):
            found.append((len(m.group(1)), heading_text(m.group(2) or ""), None))
            continue
        for jm in _JSX_HEADING.finditer(scan):
            idm = re.search(r"""\bid=(?:"([^"]*)"|'([^']*)')""", jm.group(2) or "")
            lit = (idm.group(1) if idm.group(1) is not None else idm.group(2)) if idm else None
            found.append((int(jm.group(1)), heading_text(jm.group(3)), lit))
    slugger = Slugger()
    for id_ in explicit:
        slugger.reserve(id_)
    headings = [
        (depth, text, lit if lit is not None else slugger.slug(text)) for depth, text, lit in found
    ]
    ids = set(explicit) | {h[2] for h in headings}
    ids.discard("")
    return headings, ids


# --- Docs index --------------------------------------------------------------

INDEX_ROOTS = ("docs", "quickstart")
# Pages that are not MDX (the API reference renders the OpenAPI spec).
EXTRA_PAGES = {"/reference": "API Reference"}


def build_index(site: Path) -> tuple[list[str], dict[str, set[str]]]:
    """Return (index lines for the prompt, url -> section ids) for a site tree."""
    app = site / "app"
    lines: list[str] = []
    pages: dict[str, set[str]] = {}
    for root in INDEX_ROOTS:
        for page in sorted((app / root).rglob("page.mdx")):
            rel = page.relative_to(app).parent
            if any(p.startswith(("[", "(", "_")) for p in rel.parts):
                continue
            url = "/" + rel.as_posix()
            headings, ids = collect_headings(page.read_text(encoding="utf-8", errors="replace"))
            pages[url] = ids
            title = next((t for d, t, _ in headings if d == 1 and t), "")
            lines.append(f"{url}\t{title}" if title else url)
            for depth, text, id_ in headings:
                if depth > 1 and id_ and text:
                    lines.append(f"  {url}#{id_}\t{text}")
    for url, title in EXTRA_PAGES.items():
        if (app / url.lstrip("/") / "page.js").is_file():
            pages[url] = set()
            lines.append(f"{url}\t{title}")
    return lines, pages


def load_index(path: Path) -> dict[str, set[str]]:
    """Read the url -> ids map written next to the index (`<index>.json`)."""
    if not path.is_file():
        return {}
    return {u: set(ids) for u, ids in json.loads(path.read_text()).items()}


def link_resolves(url: str, pages: dict[str, set[str]]) -> bool:
    path, _, frag = url.partition("#")
    path = path.rstrip("/") or "/"
    if path not in pages:
        return False
    return not frag or frag in pages[path]


# --- Check the post ----------------------------------------------------------

_SECTION = re.compile(r"^##\s+(\d+)\.\s+(.+?)\s*$", re.MULTILINE)
_LEARN_MORE = re.compile(r"_Learn more in the \[[^\]]*\]\(([^)\s]+)\)\._")
_MAP = re.compile(r"<!--\s*RELEASE_POST_PRS\s*-->(.*?)<!--\s*/RELEASE_POST_PRS\s*-->", re.DOTALL)
_FEATURE_HEADINGS = ("major new features", "breaking changes")


def post_sections(post: str) -> list[dict]:
    """Each `## N. Title` section of the post, with its docs link (or None)."""
    marks = list(_SECTION.finditer(post))
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(post)
        body = post[m.end() : end]
        nxt = re.search(r"^##\s", body, re.MULTILINE)  # stop at e.g. "## What's Next"
        if nxt:
            body = body[: nxt.start()]
        link = _LEARN_MORE.search(body)
        out.append({"title": m.group(2), "body": body, "docs": link.group(1) if link else None})
    return out


def body_pr_refs(release_body: str) -> set[int]:
    """PR numbers on the release body's feature bullets (the refs a section may claim)."""
    allowed: set[int] = set()
    current = False
    for ln in release_body.splitlines():
        h = re.match(r"#{2,}\s+(.*\S)", ln)
        if h:
            current = h.group(1).strip().lower().startswith(_FEATURE_HEADINGS)
            continue
        if current and ln.lstrip().startswith(("-", "*")):
            allowed.update(int(n) for n in re.findall(r"#(\d+)", ln))
    return allowed


def feature_map(format_out: str) -> dict[str, dict]:
    m = _MAP.search(format_out)
    if not m:
        return {}
    try:
        items = json.loads(m.group(1).strip())
    except json.JSONDecodeError:
        return {}
    out = {}
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and str(item.get("title", "")).strip():
            out[str(item["title"]).strip()] = item
    return out


def check(
    post: str,
    format_out: str,
    release_body: str,
    pages: dict[str, set[str]],
    flags: dict[str, dict],
    docs_on_flag_prs: set[int],
    version: str,
    date: str,
) -> tuple[dict, list[str]]:
    """Return (features.json data, report lines for the PR body)."""
    fmap = feature_map(format_out)
    allowed = body_pr_refs(release_body)
    features, missing, unresolved, flagged, no_note = [], [], [], [], []
    for sec in post_sections(post):
        item = fmap.get(sec["title"], {})
        prs = []
        for r in item.get("pr_refs", []) or []:
            try:
                n = int(r)
            except (TypeError, ValueError):
                continue
            if n in allowed and n not in prs:
                prs.append(n)
        flag = item.get("flag")
        if not (isinstance(flag, str) and flag in flags and not flags[flag]["on_by_default"]):
            flag = None
        held = [n for n in prs if n in docs_on_flag_prs]
        docs = sec["docs"]
        if docs is None:
            missing.append(sec["title"])
        elif not link_resolves(docs, pages):
            unresolved.append((sec["title"], docs))
        if flag or held:
            flagged.append((sec["title"], flag, held))
            if flag and f"`{flag}`" not in sec["body"]:
                no_note.append((sec["title"], flag))
        features.append({"title": sec["title"], "docs": docs, "flag": flag, "prs": prs})

    data = {"version": version, "date": date, "post": f"/releases/{version}", "features": features}

    report = ["### Docs links", ""]
    if not features:
        report.append(
            "No numbered feature sections were found in the post, "
            "so no `features.json` was written."
        )
        return data, report
    if not (missing or unresolved or no_note):
        report.append("Every feature in the post links to its docs.")
    else:
        report.append(
            "Every feature in the post needs a “Learn more” link to its docs, and an "
            "off-by-default feature needs a note on how to turn it on. Fix these in "
            "`page.mdx` before this PR merges, and update `features.json` to match:"
        )
        report.append("")
        for title in missing:
            report.append(
                f"- DOCS_MISSING: **{title}** has no docs link. "
                "No docs page or section matches it yet: write the docs, then add the link."
            )
        for title, url in unresolved:
            report.append(
                f"- **{title}** links `{url}`, which isn't a docs page or section on the site."
            )
        for title, flag in no_note:
            report.append(
                f"- **{title}** is behind the off-by-default release flag `{flag}`, "
                "but its section "
                "doesn't say how to turn it on."
            )
    if flagged:
        report += ["", "#### Features behind a release flag", ""]
        report.append(
            "This post announces these off-by-default features, so their docs are due now, "
            "each with a note that the feature is off by default and how to turn it on. "
            "Doc-sync held back the docs of the PRs listed here (labeled `docs-on-flag`). "
            "After this post merges, run the Doc sync workflow for each one, with its "
            "number as `pr`."
        )
        report.append("")
        for title, flag, held in flagged:
            key = f"`{flag}`" if flag else "no key named"
            prs = (
                "held-back PRs " + ", ".join(f"#{n}" for n in held)
                if held
                else "no PR labeled `docs-on-flag`; check that its docs exist"
            )
            report.append(f"- **{title}** ({key}): {prs}")
    return data, report


# --- features.json, formatted the way the site's Prettier check expects ------


def to_json(data: dict, width: int = 80) -> str:
    """JSON in Prettier's layout: 2-space indent, number arrays filled to the width."""

    def dump(v, indent: int, prefix_len: int) -> str:
        pad = " " * indent
        if isinstance(v, dict):
            if not v:
                return "{}"
            items = []
            for k, x in v.items():
                key = json.dumps(k, ensure_ascii=False) + ": "
                items.append(pad + "  " + key + dump(x, indent + 2, indent + 2 + len(key)))
            return "{\n" + ",\n".join(items) + "\n" + pad + "}"
        if isinstance(v, list):
            if not v:
                return "[]"
            if all(isinstance(x, int) and not isinstance(x, bool) for x in v):
                one = "[" + ", ".join(str(x) for x in v) + "]"
                # +1 for a trailing comma after the value
                if prefix_len + len(one) + 1 <= width:
                    return one
                rows, row = [], ""
                for x in v:
                    cell = str(x) + ","
                    if row and indent + 2 + len(row) + 1 + len(cell) > width:
                        rows.append(row)
                        row = cell
                    else:
                        row = f"{row} {cell}" if row else cell
                rows.append(row[:-1])
                return "[\n" + "\n".join(pad + "  " + r for r in rows) + "\n" + pad + "]"
            return (
                "[\n"
                + ",\n".join(pad + "  " + dump(x, indent + 2, indent + 2) for x in v)
                + "\n"
                + pad
                + "]"
            )
        return json.dumps(v, ensure_ascii=False)

    return dump(data, 0, 0) + "\n"


# --- CLI ---------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("flags")
    f.add_argument("--feature-flags-py", type=Path, required=True)
    f.add_argument("--out", type=Path, required=True)

    i = sub.add_parser("index")
    i.add_argument("--site", type=Path, required=True)
    i.add_argument("--out", type=Path, required=True, help="prompt index; ids go to <out>.json")

    c = sub.add_parser("check")
    c.add_argument("--post", type=Path, required=True)
    c.add_argument("--format-out", type=Path, required=True)
    c.add_argument("--release-body", type=Path, required=True)
    c.add_argument("--index", type=Path, required=True)
    c.add_argument("--flags", type=Path, required=True)
    c.add_argument("--docs-on-flag-prs", type=Path, help="one PR number per line")
    c.add_argument("--version", required=True)
    c.add_argument("--date", required=True)
    c.add_argument("--features-out", type=Path, required=True)
    c.add_argument("--report-out", type=Path, required=True)

    a = ap.parse_args(argv)
    if a.cmd == "flags":
        snap = snapshot_flags(a.feature_flags_py)
        a.out.write_text(json.dumps(snap, indent=2, sort_keys=True) + "\n")
        off = sum(1 for v in snap.values() if not v["on_by_default"])
        print(f"{len(snap)} release flags, {off} off by default")
    elif a.cmd == "index":
        lines, pages = build_index(a.site)
        a.out.write_text("\n".join(lines) + ("\n" if lines else ""))
        Path(f"{a.out}.json").write_text(json.dumps({u: sorted(s) for u, s in pages.items()}))
        print(f"Indexed {len(pages)} docs pages, {len(lines) - len(pages)} listed sections.")
    else:

        def read(p: Path | None) -> str:
            return p.read_text(encoding="utf-8", errors="replace") if p and p.is_file() else ""

        flags = json.loads(read(a.flags) or "{}")
        held = {int(n) for n in re.findall(r"\d+", read(a.docs_on_flag_prs))}
        data, report = check(
            read(a.post),
            read(a.format_out),
            read(a.release_body),
            load_index(Path(f"{a.index}.json")),
            flags,
            held,
            a.version,
            a.date,
        )
        if data["features"]:
            a.features_out.write_text(to_json(data))
        a.report_out.write_text("\n".join(report) + "\n")
        print("\n".join(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
