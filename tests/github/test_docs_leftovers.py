from __future__ import annotations

import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github/scripts/changelog/docs_leftovers.py"
WORKFLOW = ROOT / ".github/workflows/docs-leftovers.yml"
mod = runpy.run_path(str(SCRIPT))
dev_minor = mod["dev_minor"]
is_published = mod["is_published"]
is_doc_sync_pr = mod["is_doc_sync_pr"]
added_lines = mod["added_lines"]
corpus_hits = mod["corpus_hits"]
missing_paths = mod["missing_paths"]
decide = mod["decide"]
comment_body = mod["comment_body"]
summary_table = mod["summary_table"]
Facts = mod["Facts"]
MARKER = mod["MARKER"]


def facts(**kw):
    base = {
        "number": 7,
        "base": "0.18-docs",
        "product_pr": 123,
        "labels": [],
        "product_labels": [],
    }
    base.update(kw)
    return Facts(**base)


def test_dev_minor_matches_doc_sync():
    assert dev_minor('VERSION = "0.28.0.dev0"\n') == (0, 28)
    with pytest.raises(ValueError):
        dev_minor("VERSION = 'dev'")


@pytest.mark.parametrize(
    ("branch", "ahead", "expected"),
    [
        ("0.18-docs", 0, True),
        ("0.18-docs", 2, False),  # commits not yet on main: not published
        ("0.28-docs", 0, False),  # the release in development
        ("0.29-docs", 0, False),
        ("main", 0, False),
        ("1.2-docs-old", 0, False),
    ],
)
def test_is_published(branch, ahead, expected):
    assert is_published(branch, (0, 28), ahead) is expected


def pr(**kw):
    base = {
        "author": {"login": "app/omnigent-ci"},
        "headRefName": "auto/docs/pr-123",
        "body": "<!-- doc-sync -->\nDocs for #123",
    }
    base.update(kw)
    return base


def test_only_doc_sync_prs_are_eligible():
    assert is_doc_sync_pr(pr())
    assert is_doc_sync_pr(pr(author={"login": "omnigent-ci[bot]"}))
    assert not is_doc_sync_pr(pr(author={"login": "someone"}))
    assert not is_doc_sync_pr(pr(headRefName="feat/docs-carry"))
    assert not is_doc_sync_pr(pr(body="Hand-written docs"))
    assert not is_doc_sync_pr(pr(body=None))


def test_added_lines_keeps_only_substantive_text():
    patch = "\n".join(
        [
            "+++ b/app/docs/x/page.mdx",
            "+import { Callout } from '@/components/Callout'",
            "+",
            "+```bash",
            "+| --- | --- |",
            "+</Callout>",
            "+Run `omni sandbox start`   to start   a managed sandbox.",
            "+| `--features` | Turns release features on |",
            "-An old line that was removed from the page.",
            " A context line that was already there.",
        ]
    )
    assert added_lines(patch) == [
        "Run `omni sandbox start` to start a managed sandbox.",
        "| `--features` | Turns release features on |",
    ]


def test_corpus_hits_ignores_whitespace_and_names_files():
    corpus = {
        "app/docs/a/page.mdx": "intro\nRun `omni sandbox start` to start a managed sandbox.",
        "app/docs/b/page.mdx": "| `--features` | Turns release features on |",
    }
    lines = [
        "Run `omni sandbox start` to start a managed sandbox.",
        "| `--features` | Turns release features on |",
        "A sentence that never landed on main anywhere.",
    ]
    hits, where, missing = corpus_hits(lines, corpus)
    assert hits == 2
    assert where == {"app/docs/a/page.mdx": 1, "app/docs/b/page.mdx": 1}
    assert missing == ["A sentence that never landed on main anywhere."]


def test_missing_paths():
    tree = {
        "app",
        "app/docs",
        "app/docs/build",
        "app/docs/build/tools",
        "lib",
        "lib/nav.js",
        "app/docs/build/tools/page.mdx",
    }
    files = [
        {"filename": "app/docs/build/tools/page.mdx", "status": "modified"},
        {"filename": "app/docs/interact/web-ui/page.mdx", "status": "modified"},
        {"filename": "app/docs/build/new-thing/page.mdx", "status": "added"},
        {"filename": "app/docs/gone/new-thing/page.mdx", "status": "added"},
        {"filename": "lib/nav.js", "status": "renamed", "previous_filename": "lib/old-nav.js"},
    ]
    assert missing_paths(files, tree.__contains__) == [
        "app/docs/interact/web-ui/page.mdx",
        "app/docs/gone/new-thing/page.mdx",
        "lib/old-nav.js",
    ]


@pytest.mark.parametrize(
    ("kw", "action"),
    [
        ({"labels": ["docs-held"], "lines": 10, "hits": 10}, "held"),
        ({"labels": ["docs-held"], "product_labels": ["docs-on-flag"]}, "held"),
        ({"product_labels": ["docs-on-flag"], "lines": 10, "hits": 10}, "hold"),
        ({"labels": ["docs-leftover"]}, "skip"),
        ({"labels": ["docs-leftover"], "lines": 10, "hits": 9}, "skip"),
        # A leftover closes once all of its content is on main.
        ({"labels": ["docs-leftover"], "lines": 10, "hits": 10}, "on-main"),
        ({"lines": 10, "hits": 10}, "on-main"),
        # Mostly on main is not enough to close: nothing may be lost unseen.
        ({"lines": 10, "hits": 9, "merges_cleanly": True}, "leftover"),
        ({"lines": 100, "hits": 99, "merges_cleanly": True}, "leftover"),
        ({"lines": 10, "hits": 8, "merges_cleanly": True}, "retarget"),
        ({"lines": 10, "hits": 8, "merges_cleanly": False}, "leftover"),
        ({"lines": 10, "hits": 8, "missing_on_main": ["a", "b", "c", "d"]}, "leftover"),
        ({"lines": 0, "hits": 0, "merges_cleanly": True}, "retarget"),
    ],
)
def test_decide_order(kw, action):
    assert decide(facts(**kw)).action == action


def test_decide_names_missing_files():
    dec = decide(facts(lines=4, hits=0, missing_on_main=["a", "b", "c", "d"]))
    assert dec.reason == "not on main: a, b, c and 1 more"


def test_partly_on_main_lists_the_missing_lines():
    missing = [f"Line that never landed number {i}." for i in range(25)]
    f = facts(lines=250, hits=225, missing_lines=missing, merges_cleanly=True)
    dec = decide(f)
    assert (dec.action, dec.reason) == ("leftover", "25 of 250 added lines are not on main")
    body = comment_body(dec, f, "omnigent-ai/omnigent")
    assert body.startswith(MARKER)
    assert "25 of its 250 added lines aren't" in body
    assert "Line that never landed number 19." in body
    assert "Line that never landed number 20." not in body
    assert "5 more lines aren't shown." in body
    assert "Either way, close this PR." in body
    assert "omnigent-ai/omnigent#123" in body


def test_hold_comment_explains_the_flag():
    f = facts(product_labels=["docs-on-flag"])
    dec = decide(f)
    assert dec.reason == "product PR #123 is labeled docs-on-flag"
    body = comment_body(dec, f, "omnigent-ai/omnigent")
    assert body.startswith(MARKER)
    assert "omnigent-ai/omnigent#123 is labeled `docs-on-flag`" in body
    assert "labeled `docs-held`, and the leftover sweep skips it" in body
    assert "handles this PR like any other" in body


def test_act_labels_held_prs_and_comments_once(monkeypatch):
    calls = []
    act = mod["act"]
    monkeypatch.setitem(act.__globals__, "run", lambda cmd, **kw: calls.append(cmd))
    args = type("A", (), {"site_repo": "o/site", "product_repo": "o/product"})()
    f = facts(product_labels=["docs-on-flag"])
    act(args, decide(f), f)
    assert calls[0] == ["gh", "pr", "edit", "7", "--repo", "o/site", "--add-label", "docs-held"]
    assert calls[1][:5] == ["gh", "pr", "comment", "7", "--repo"]
    # Next run the label is there, so the PR is left alone and gets no second comment.
    f.labels.append("docs-held")
    calls.clear()
    act(args, decide(f), f)
    assert calls == []


def test_comments_carry_the_marker_and_the_facts():
    f = facts(lines=10, hits=10, where={"app/docs/a/page.mdx": 7, "lib/x.js": 3})
    on_main = comment_body(decide(f), f, "omnigent-ai/omnigent")
    assert on_main.startswith(MARKER)
    assert "All 10 of its added lines" in on_main
    assert on_main.index("app/docs/a/page.mdx") < on_main.index("lib/x.js")

    f = facts(lines=10, hits=0, merges_cleanly=False)
    leftover = comment_body(decide(f), f, "omnigent-ai/omnigent")
    assert "omnigent-ai/omnigent#123" in leftover
    assert "(conflicts with main)" in leftover
    assert "`0.18-docs`" in leftover


def test_on_main_comment_with_one_line():
    f = facts(lines=1, hits=1, where={"app/docs/a/page.mdx": 1})
    body = comment_body(decide(f), f, "omnigent-ai/omnigent")
    assert "Its one added line is on `main`, in:" in body
    assert "All 1" not in body


def test_summary_table():
    decs = [decide(facts(lines=10, hits=10))]
    out = summary_table(decs, ["0.11-docs"], apply=False)
    assert "Dry run" in out
    assert "| #7 | 0.18-docs | on-main | all 10 added lines are on main |" in out
    assert "0.11-docs" in out


def test_workflow_is_dry_by_default():
    yml = WORKFLOW.read_text()
    assert "default: true" in yml
    assert "vars.DOCS_LEFTOVERS_APPLY == 'true'" in yml
    assert "--apply" in yml
