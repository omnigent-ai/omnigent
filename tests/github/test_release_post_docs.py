from __future__ import annotations

import json
import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github/scripts/changelog/release_post_docs.py"
mod = runpy.run_path(str(SCRIPT))
collect_headings = mod["collect_headings"]
build_index = mod["build_index"]
check = mod["check"]
to_json = mod["to_json"]
main = mod["main"]

FLAGS = {
    "chrome_browser": {"on_by_default": False, "description": "Chrome browser tab"},
    "always_on": {"on_by_default": True, "description": "Already on"},
}


def ids(source: str) -> list[str]:
    return [h[2] for h in collect_headings(source)[0]]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "# Title\n## Set up\n## Set up\n### Set up\n",
            ["title", "set-up", "set-up-1", "set-up-2"],
        ),
        ("## Use [the CLI](/docs/cli) with `--full-history`\n", ["use-the-cli-with-full-history"]),
        ("## Logo ![logo](/a.png) and **bold** text\n", ["logo-and-bold-text"]),
        ("## Don&apos;t {props.x} break <Badge>beta</Badge>\n", ["dont-break-beta"]),
        ("## Closing hashes ##\n", ["closing-hashes"]),
        ("```bash\n# not a heading\n```\n## Real\n", ["real"]),
        ("## ???\n## Next\n", ["", "next"]),
    ],
)
def test_heading_ids_follow_the_site_rule(source: str, expected: list[str]) -> None:
    assert ids(source) == expected


def test_literal_ids_are_reserved_and_win() -> None:
    source = '<div id="setup" />\n## Setup\n<h2 id="custom">Setup</h2>\n## Setup\n'
    headings, all_ids = collect_headings(source)
    assert [h[2] for h in headings] == ["setup-1", "custom", "setup-2"]
    assert all_ids == {"setup", "setup-1", "custom", "setup-2"}


def test_multiline_jsx_heading() -> None:
    source = (
        '## Share\n\n<h3 id="viewers">\n  Viewers don\'t see files\n</h3>\n\n'
        "<h4>\n  Other\n</h4>\n"
    )
    assert collect_headings(source)[0] == [
        (2, "Share", "share"),
        (3, "Viewers don't see files", "viewers"),
        (4, "Other", "other"),
    ]


def _site(tmp_path: Path) -> Path:
    for rel, text in {
        "docs/use/page.mdx": "# Use\n## Import chats\n#### Deep detail\n",
        "docs/[slug]/page.mdx": "# Dynamic\n",
        "quickstart/install/page.mdx": "# Install\n## macOS\n",
    }.items():
        p = tmp_path / "app" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    (tmp_path / "app/reference").mkdir(parents=True)
    (tmp_path / "app/reference/page.js").write_text("export default 1")
    return tmp_path


def test_index_lists_pages_and_sections(tmp_path: Path) -> None:
    lines, pages = build_index(_site(tmp_path))
    assert lines == [
        "/docs/use\tUse",
        "  /docs/use#import-chats\tImport chats",
        "  /docs/use#deep-detail\tDeep detail",
        "/quickstart/install\tInstall",
        "  /quickstart/install#macos\tmacOS",
        "/reference\tAPI Reference",
    ]
    assert pages["/docs/use"] == {"use", "import-chats", "deep-detail"}


POST = """Omnigent 0.27.0 is a major release.

## 1. Chrome browser tab

![TODO](TODO)

It's off by default: a server admin turns it on by adding `chrome_browser` to `OMNIGENT_FEATURES`.

_Learn more in the [Desktop](/docs/use#import-chats)._

## 2. TCP egress

Text.

## 3. Broken link

_Learn more in the [Nope](/docs/use#nope)._

## 4. Flag without note

_Learn more in the [Use](/docs/use)._

## What's Next
"""

FORMAT_OUT = """<!-- RELEASE_POST_PRS -->
[
  {"title": "Chrome browser tab", "pr_refs": [10, 99], "flag": "chrome_browser"},
  {"title": "TCP egress", "pr_refs": [11], "flag": "always_on"},
  {"title": "Broken link", "pr_refs": [12], "flag": "made_up"},
  {"title": "Flag without note", "pr_refs": [13], "flag": "chrome_browser"}
]
<!-- /RELEASE_POST_PRS -->"""

BODY = (
    "## Major new features\n\n- Chrome (#10)\n- TCP (#11)\n- Broken (#12)\n- Note (#13)\n\n"
    "## Bug fixes\n\n- Fix (#99)\n"
)


def test_check_reports_missing_links_and_flags() -> None:
    pages = {"/docs/use": {"use", "import-chats"}}
    data, report = check(POST, FORMAT_OUT, BODY, pages, FLAGS, {10}, "0.27.0", "2026-12-20")
    assert data["post"] == "/releases/0.27.0"
    assert data["features"] == [
        {
            "title": "Chrome browser tab",
            "docs": "/docs/use#import-chats",
            "flag": "chrome_browser",
            "prs": [10],
        },
        {"title": "TCP egress", "docs": None, "flag": None, "prs": [11]},
        {"title": "Broken link", "docs": "/docs/use#nope", "flag": None, "prs": [12]},
        {"title": "Flag without note", "docs": "/docs/use", "flag": "chrome_browser", "prs": [13]},
    ]
    text = "\n".join(report)
    assert "- DOCS_MISSING: **TCP egress**" in text
    assert "**Broken link** links `/docs/use#nope`" in text
    assert (
        "**Flag without note** is behind the off-by-default release flag `chrome_browser`" in text
    )
    assert "**Chrome browser tab** (`chrome_browser`): held-back PRs #10" in text
    assert "**Flag without note** (`chrome_browser`): no PR labeled `docs-on-flag`" in text
    assert "Chrome browser tab** has no docs" not in text
    assert "update `features.json` to match:" in text


def test_check_held_pr_without_flag_key() -> None:
    pages = {"/docs/use": {"use", "import-chats"}}
    _, report = check(POST, FORMAT_OUT, BODY, pages, FLAGS, {11}, "0.27.0", "2026-12-20")
    assert "- **TCP egress** (no key named): held-back PRs #11" in report


def test_check_all_linked() -> None:
    post = "## 1. A\n\n_Learn more in the [Use](/docs/use/)._\n"
    data, report = check(post, "", "", {"/docs/use": set()}, {}, set(), "0.27.0", "d")
    assert data["features"][0]["docs"] == "/docs/use/"
    assert "Every feature in the post links to its docs." in report


def test_check_without_sections_writes_no_features(tmp_path: Path) -> None:
    post = tmp_path / "post.md"
    post.write_text("### Major new features\n\n- Raw body (#1)\n")
    out = tmp_path / "features.json"
    report = tmp_path / "report.md"
    for name in ("fmt", "body", "idx", "flags"):
        (tmp_path / name).write_text("")
    args = {
        "--post": post,
        "--format-out": tmp_path / "fmt",
        "--release-body": tmp_path / "body",
        "--index": tmp_path / "idx",
        "--flags": tmp_path / "flags",
        "--version": "0.27.0",
        "--date": "d",
        "--features-out": out,
        "--report-out": report,
    }
    main(["check", *[str(x) for kv in args.items() for x in kv]])
    assert not out.exists()
    assert "No numbered feature sections" in report.read_text()


def test_to_json_matches_prettier_layout() -> None:
    data = {
        "features": [
            {"title": "A “b”", "prs": [1, 2]},
            {"title": "Many", "prs": list(range(18000, 18012))},
        ]
    }
    assert to_json(data) == (
        "{\n"
        '  "features": [\n'
        '    {\n      "title": "A “b”",\n      "prs": [1, 2]\n    },\n'
        "    {\n"
        '      "title": "Many",\n'
        '      "prs": [\n'
        "        18000, 18001, 18002, 18003, 18004, 18005, 18006, 18007, 18008, 18009,\n"
        "        18010, 18011\n"
        "      ]\n"
        "    }\n"
        "  ]\n"
        "}\n"
    )
    assert json.loads(to_json(data)) == data


def test_flag_snapshot_reads_the_real_module() -> None:
    snap = mod["snapshot_flags"](ROOT / "omnigent/server/feature_flags.py")
    assert snap and all(set(v) == {"on_by_default", "description"} for v in snap.values())
    assert any(not v["on_by_default"] for v in snap.values())
