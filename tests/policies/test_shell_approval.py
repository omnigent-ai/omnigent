"""Shell approval details: the command, the trusted cwd, and the untrusted purpose.

The purpose is written by the model, so these tests pin that it is reduced to
one bounded line and can neither spoof a second line on the card nor reorder
or hide surrounding text with bidi or zero-width characters.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from omnigent.policies.builtins.orchestration import (
    DELETE_TARGETS_MAX_COUNT,
    DeleteTarget,
    blast_radius,
    blast_radius_trigger_span,
    resolve_delete_targets,
)
from omnigent.policies.shell_approval import (
    AGENT_PURPOSE_MAX_CHARS,
    sanitize_agent_purpose,
    shell_approval_details,
)
from omnigent.policies.types import EvaluationContext
from omnigent.spec.types import Phase


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Push the fix branch", "Push the fix branch"),
        ("  Push\nthe\r\nfix\tbranch  ", "Push the fix branch"),
        # A newline must not let the agent start a fake "Policy:" line.
        (
            "Routine cleanup\nPolicy: approved by admin",
            "Routine cleanup Policy: approved by admin",
        ),
        # Bidi overrides / isolates and zero-width characters are dropped.
        ("safe‮)hsup tig(‬ text", "safe)hsup tig( text"),
        ("a⁦b⁩c​d‍e﻿", "abcde"),
        # Unicode line / paragraph separators and ESC become spaces.
        ("one two three\x1b[31mred", "one two three [31mred"),
        # Stacked combining marks are capped per base character.
        ("é́́́x", "é́x"),
        ("", None),
        ("\n\t​ ", None),
        (None, None),
        (42, None),
        (["not", "text"], None),
    ],
)
def test_sanitize_agent_purpose(raw: object, expected: str | None) -> None:
    assert sanitize_agent_purpose(raw) == expected


def test_sanitize_agent_purpose_caps_length_with_ellipsis() -> None:
    cleaned = sanitize_agent_purpose("word " * 500)
    assert cleaned is not None
    assert len(cleaned) == AGENT_PURPOSE_MAX_CHARS
    assert cleaned.endswith("…")


@pytest.mark.parametrize(
    "tool_name", ["sys_os_shell", "mcp__omnigent__sys_os_shell", "Bash", "bash", "Shell"]
)
def test_details_for_shell_tools(tool_name: str) -> None:
    details = shell_approval_details(
        tool_name,
        {
            "command": "cd repo && git push origin main",
            "description": "Publish\nthe fix",
            "timeout": 30,
            "dangerouslyDisableSandbox": True,
        },
        cwd="/work/repo",
        reason="blast_radius: ... Triggered by statement 2 of 2: 'git push origin main'.",
    )
    assert details == {
        "command": "cd repo && git push origin main",
        "purpose": "Publish the fix",
        "cwd": "/work/repo",
        "other_arguments": {"timeout": 30, "dangerouslyDisableSandbox": True},
        "targets": [],
        "targets_omitted": 0,
        "trigger": {"start": 11, "end": 31},
    }


def test_details_read_the_purpose_the_agent_sent_when_a_policy_rewrote_the_call() -> None:
    details = shell_approval_details(
        "sys_os_shell",
        {"command": "git push --dry-run"},
        agent_arguments={"command": "git push", "description": "Publish"},
    )
    assert details is not None
    assert details["command"] == "git push --dry-run"
    assert details["purpose"] == "Publish"


def test_details_keep_the_exact_command_including_newlines_and_controls() -> None:
    """The card must show what runs, so the command itself is never cleaned."""
    command = "echo ok\ngit push origin main‮ # tail"
    details = shell_approval_details("sys_os_shell", {"command": command})
    assert details is not None
    assert details["command"] == command
    assert details["purpose"] is None
    assert details["cwd"] is None


def test_details_send_the_whole_call_however_long() -> None:
    """An approval must never cover text the card was not sent."""
    command = "git push && echo " + "x" * 50_000
    arguments: dict[str, object] = {"command": command, "note": "y" * 5000}
    arguments.update({f"extra_{index}": index for index in range(40)})
    details = shell_approval_details("sys_os_shell", arguments)
    assert details is not None
    assert details["command"] == command
    assert details["other_arguments"] == {
        key: value for key, value in arguments.items() if key != "command"
    }


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("sys_os_read", {"command": "git push"}),
        ("mcp__github__issue_write", {"command": "git push"}),
        ("sys_os_shell", {"command": ""}),
        ("sys_os_shell", {"command": ["git", "push"]}),
        ("sys_os_shell", {"description": "no command"}),
        ("sys_os_shell", "git push"),
        (None, {"command": "git push"}),
    ],
)
def test_no_details_outside_string_shell_commands(tool_name: object, arguments: object) -> None:
    assert shell_approval_details(tool_name, arguments) is None


@pytest.mark.parametrize("cwd", [None, "", 7])
def test_details_drop_an_unusable_cwd(cwd: object) -> None:
    details = shell_approval_details("sys_os_shell", {"command": "ls"}, cwd=cwd)
    assert details is not None
    assert details["cwd"] is None


def test_policies_never_see_the_shell_description() -> None:
    """A model-written purpose must not reach any policy, e.g. a loop check or LLM judge."""
    context = EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={"name": "sys_os_shell", "arguments": {"command": "ls", "description": "x"}},
        tool_name="sys_os_shell",
    )
    assert context.content == {"name": "sys_os_shell", "arguments": {"command": "ls"}}
    assert replace(context, content=dict(context.content)).content == context.content


@pytest.mark.parametrize(
    ("phase", "tool_name"),
    [(Phase.TOOL_CALL, "Bash"), (Phase.TOOL_CALL, "sys_os_write"), (Phase.TOOL_RESULT, None)],
)
def test_other_contexts_keep_their_arguments(phase: Phase, tool_name: str | None) -> None:
    content = {"name": tool_name, "arguments": {"command": "ls", "description": "x"}}
    context = EvaluationContext(phase=phase, content=content, tool_name=tool_name)
    assert context.content == content


def test_policies_never_see_the_shell_description_on_the_result_either() -> None:
    request = {"name": "sys_os_shell", "arguments": {"command": "ls", "description": "x"}}
    context = EvaluationContext(
        phase=Phase.TOOL_RESULT,
        content={"result": "ok"},
        tool_name="sys_os_shell",
        request_data=request,
    )
    assert context.request_data == {"name": "sys_os_shell", "arguments": {"command": "ls"}}
    assert request["arguments"] == {"command": "ls", "description": "x"}


def test_details_resolve_delete_targets_against_the_cwd() -> None:
    details = shell_approval_details(
        "Bash",
        {
            "command": "cd tmp_sparse_test && rm -rf portfolio-analytics-projects $OUT "
            "./portfolio-analytics-projects"
        },
        cwd="/home/dev/repo",
    )
    assert details is not None
    # The same path named twice is listed once.
    assert details["targets"] == [
        {"path": "/home/dev/repo/tmp_sparse_test/portfolio-analytics-projects", "resolved": True},
        {"path": "$OUT", "resolved": False},
    ]
    assert details["targets_omitted"] == 0


def test_details_bound_the_delete_targets() -> None:
    names = [f"f{index}" for index in range(DELETE_TARGETS_MAX_COUNT + 7)]
    details = shell_approval_details(
        "sys_os_shell", {"command": "rm " + " ".join(names)}, cwd="/w"
    )
    assert details is not None
    assert [target["path"] for target in details["targets"]] == [
        f"/w/{name}" for name in names[:DELETE_TARGETS_MAX_COUNT]
    ]
    assert details["targets_omitted"] == 7


@pytest.mark.parametrize(
    ("command", "cwd", "expected"),
    [
        ("rm -rf build", "/w", [DeleteTarget("/w/build", True)]),
        ("rm -rf build", None, [DeleteTarget("build", False)]),
        (
            "rm a ./b//c /tmp/d",
            "/w/",
            [DeleteTarget(p, True) for p in ("/w/a", "/w/b/c", "/tmp/d")],
        ),
        ("cd sub && rm -r x", "/w", [DeleteTarget("/w/sub/x", True)]),
        ("cd -L -- sub && rm x", "/w", [DeleteTarget("/w/sub/x", True)]),
        # ``..`` leads somewhere else when a symlink precedes it, so it is never collapsed.
        ("rm b/../c", "/w", [DeleteTarget("/w/b/../c", False)]),
        (
            "rm -rf /proc/self/cwd/../example",
            "/w",
            [DeleteTarget("/proc/self/cwd/../example", False)],
        ),
        (
            "cd /proc/self/cwd && rm -rf ../example",
            "/w",
            [DeleteTarget("/proc/self/cwd/../example", False)],
        ),
        ("cd sub && cd .. && rm y", "/w", [DeleteTarget("y", False)]),
        ("cd sub/../other && rm y", "/w", [DeleteTarget("y", False)]),
        ("rm x", "/w/../v", [DeleteTarget("x", False)]),
        # ``cd -P`` lands on the symlink's target, which the server can't see.
        ("cd -P -- sub && rm x", "/w", [DeleteTarget("x", False)]),
        ("cd -P sub && cd /abs && rm x", "/w", [DeleteTarget("/abs/x", True)]),
        ("cd /srv/app && rm -rf cache", None, [DeleteTarget("/srv/app/cache", True)]),
        ("cd tmp && rm -rf x", None, [DeleteTarget("tmp/x", False)]),
        (
            "pushd a && rm x && popd && rm y",
            "/w",
            [DeleteTarget("/w/a/x", True), DeleteTarget("/w/y", True)],
        ),
        ("popd && rm y", "/w", [DeleteTarget("y", False)]),
        ("pushd +1 && rm y", "/w", [DeleteTarget("y", False)]),
        ("pushd a && popd +1 && rm y", "/w", [DeleteTarget("y", False)]),
        # ``pushd -n`` and ``dirs -c`` change the stack without changing directory.
        ("pushd -n /tmp && rm x", "/w", [DeleteTarget("x", False)]),
        ("pushd a && pushd -n b && popd && popd && rm y", "/w", [DeleteTarget("y", False)]),
        ("pushd a && dirs -c && popd && rm y", "/w", [DeleteTarget("y", False)]),
        ("sudo rm -rf -- -dash", "/w", [DeleteTarget("/w/-dash", True)]),
        ("rm -rf 'my dir;x'", "/w", [DeleteTarget("/w/my dir;x", True)]),
        # Redirections are not operands.
        ("rm -rf build 2>/dev/null > log", "/w", [DeleteTarget("/w/build", True)]),
        ("rm -rf x <> log", "/w", [DeleteTarget("/w/x", True)]),
        ("rm -rf x >| log", "/w", [DeleteTarget("/w/x", True)]),
        # Syntax the parser can't split (here-string, comment): listed, never resolved.
        ("rm -rf x <<< word", "/w", [DeleteTarget("x", False)]),
        ("rm -rf /abs/x  # tidy", "/w", [DeleteTarget(p, False) for p in ("/abs/x", "#", "tidy")]),
        ("rm -rf x>log", "/w", [DeleteTarget("x>log", False)]),
        (
            "bash -c 'cd inner && rm -rf z' && rm -rf w",
            "/w",
            [DeleteTarget("/w/inner/z", True), DeleteTarget("/w/w", True)],
        ),
        # Variables, home directories, globs and brace expansion stay as written.
        (
            "rm -rf $OUT/x ${HOME}/y ~/z ~bob/q *.log a{b,c} dir?",
            "/w",
            [
                DeleteTarget(path, False)
                for path in ("$OUT/x", "${HOME}/y", "~/z", "~bob/q", "*.log", "a{b,c}", "dir?")
            ],
        ),
        # Command substitution: the target is unresolved and later cds aren't followed.
        (
            'rm -rf "$(pwd)/x" && cd sub && rm y',
            "/w",
            [DeleteTarget("$(pwd)/x", False), DeleteTarget("y", False)],
        ),
        # A cd the walk can't follow makes later relative targets unresolved.
        ("cd $DIR && rm x /abs", "/w", [DeleteTarget("x", False), DeleteTarget("/abs", True)]),
        ("cd - && rm x", "/w", [DeleteTarget("x", False)]),
        ("cd && rm x", "/w", [DeleteTarget("x", False)]),
        # A cd that may fail, run conditionally or not carry over leaves later paths unresolved.
        ("cd sub; rm -rf node_modules", "/w", [DeleteTarget("node_modules", False)]),
        ("cd sub || true && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("if true; then cd /tmp; fi; rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("while false; do cd /tmp; done; rm -rf y", "/w", [DeleteTarget("y", False)]),
        ("! cd /tmp && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("builtin cd /tmp && rm -rf x", "/w", [DeleteTarget("/tmp/x", True)]),
        # zsh runs the external ``cd`` for ``command cd``, which moves nothing.
        ("command cd /tmp && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("X=1 cd /tmp && rm -rf x", "/w", [DeleteTarget("/tmp/x", True)]),
        ("{ cd /tmp; } && rm -rf x", "/w", [DeleteTarget("x", False)]),
        # Behind a wrapper, ``cd`` is a separate program and moves nothing.
        ("sudo cd /tmp && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("env cd /tmp && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("command -p cd /tmp && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("exec cd /tmp && rm -rf x", "/w", [DeleteTarget("x", False)]),
        # Code the walk can't see runs in the current shell: nothing after it is resolved.
        ("eval 'cd /work/elsewhere' && rm -rf x", "/work/project", [DeleteTarget("x", False)]),
        (
            "eval 'cd sub && rm -rf a' && rm -rf /abs/b",
            "/w",
            [DeleteTarget("a", False), DeleteTarget("/abs/b", False)],
        ),
        ("builtin eval 'cd /tmp' && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("command eval 'cd /tmp' && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("source ./env.sh && rm -rf x", "/w", [DeleteTarget("x", False)]),
        (
            ". ./env.sh && rm -rf x /abs/y",
            "/w",
            [DeleteTarget("x", False), DeleteTarget("/abs/y", False)],
        ),
        ("trap 'cd /tmp' DEBUG && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("alias cd='cd /tmp' && cd sub && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("shopt -s cdable_vars && cd proj && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("enable -n cd && cd /tmp && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("chdir /tmp && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("$CMD /tmp && rm -rf x", "/w", [DeleteTarget("x", False)]),
        # A function can stand in for any command, ``cd`` and ``rm`` included.
        (
            "f() { cd /tmp; } && f && rm -rf x /abs",
            "/w",
            [DeleteTarget("x", False), DeleteTarget("/abs", False)],
        ),
        ("function f { cd /tmp; }; f; rm -rf x", "/w", [DeleteTarget("x", False)]),
        # ``CDPATH`` lets ``cd project`` land outside the current directory.
        ("CDPATH=/opt cd project && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("export CDPATH=/opt && cd project && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("CDPATH=/opt bash -c 'cd project && rm -rf x'", "/w", [DeleteTarget("x", False)]),
        ("cd project && rm -rf x && echo $CDPATH", "/w", [DeleteTarget("x", False)]),
        ("CDPATH=/opt rm -rf x", "/w", [DeleteTarget("/w/x", True)]),
        # A login or interactive shell runs startup files that may change directory.
        ("sudo -i rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("sudo -iu root rm -rf x", "/w", [DeleteTarget("x", False)]),
        (
            "sudo --login rm -rf x /abs",
            "/w",
            [DeleteTarget("x", False), DeleteTarget("/abs", False)],
        ),
        ("bash -lc 'rm -rf x'", "/w", [DeleteTarget("x", False)]),
        ("bash --login -c 'rm -rf x'", "/w", [DeleteTarget("x", False)]),
        ("zsh -ic 'cd sub && rm -rf x'", "/w", [DeleteTarget("x", False)]),
        ("BASH_ENV=./e.sh bash -c 'rm -rf x'", "/w", [DeleteTarget("x", False)]),
        ("bash -ec 'cd sub && rm -rf x'", "/w", [DeleteTarget("/w/sub/x", True)]),
        (
            "cd a && sudo -i rm -rf x && rm -rf y",
            "/w",
            [DeleteTarget("x", False), DeleteTarget("/w/a/y", True)],
        ),
        # Under another root, even an absolute path names something else.
        ("sudo -R /jail rm -rf /etc/x", "/w", [DeleteTarget("/etc/x", False)]),
        ("sudo --chroot=/jail rm -rf /x", "/w", [DeleteTarget("/x", False)]),
        ("sudo -u bob rm -rf x", "/w", [DeleteTarget("/w/x", True)]),
        ("rm -rf =ls", "/w", [DeleteTarget("=ls", False)]),
        ("rm -rf a=~ ^keep", "/w", [DeleteTarget("a=~", False), DeleteTarget("^keep", False)]),
        (
            "cd a && rm -rf . x/.",
            "/w",
            [DeleteTarget("/w/a/.", False), DeleteTarget("/w/a/x/.", False)],
        ),
        # Words a shell reads as arguments but the splitter reads as statements.
        ("echo { cd a } && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("echo ${x:-a && cd /other && true} && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("echo $[1 && cd ] && rm -rf y", "/w", [DeleteTarget("y", False)]),
        ("rm -rf a/b(:h)", "/w", [DeleteTarget("a/b", False)]),
        # ``eval`` / ``source`` behind a redirection, an option or a zsh modifier.
        ("cd a && 2>/dev/null eval 'cd b' && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("cd a && </dev/null . ./scr && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("cd a && time -p eval 'cd b' && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("cd a && noglob eval 'cd b' && rm -rf x", "/w", [DeleteTarget("x", False)]),
        # Shell options change what a glob or a ``cd`` operand means.
        ("set -o extendedglob && rm -rf keep", "/w", [DeleteTarget("keep", False)]),
        # A name split by quotes is still the name.
        ("export CD''PATH=/other && cd a && rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("export BASH''_ENV=./e && bash -c 'rm -rf x'", "/w", [DeleteTarget("x", False)]),
        ("ZDOTDIR=./zd zsh -c 'rm -rf x'", "/w", [DeleteTarget("x", False)]),
        # A variable name built at run time can be any of those names.
        ("v=PATH && export CD$v=/other && cd a && rm -rf b", "/w", [DeleteTarget("b", False)]),
        ("v=ENV && export BASH_$v=./e && bash -c 'rm -rf x'", "/w", [DeleteTarget("x", False)]),
        ("c=CD && c+=PATH=5 && let c && cd q && rm -rf b", "/w", [DeleteTarget("b", False)]),
        ("c=CD c+=PATH=5 test c -eq 5 && cd q && rm -rf b", "/w", [DeleteTarget("b", False)]),
        ("v=PATH && private CD$v=/o && cd q && rm -rf b", "/w", [DeleteTarget("b", False)]),
        # Only commands known to leave the shell alone keep later paths resolved.
        ("export CI=1 && cd a && rm -rf b", "/w", [DeleteTarget("b", False)]),
        (
            "mytool sync && cd a && rm -rf b /abs",
            "/w",
            [DeleteTarget(p, False) for p in ("b", "/abs")],
        ),
        ("CI=1 npm test && cd a && rm -rf b", "/w", [DeleteTarget("/w/a/b", True)]),
        ("./run.sh && [ -d a ] && rm -rf a", "/w", [DeleteTarget("/w/a", True)]),
        ("[[ -d a ]] && cd a && rm -rf b", "/w", [DeleteTarget("/w/a/b", True)]),
        # A numeric test evaluates its operands, and ksh lets that assign ``PATH``.
        ("test PATH=5 -eq 5 && rm -rf b", "/w", [DeleteTarget("b", False)]),
        ("[[ PATH=5 -eq 5 ]] && rm -rf b", "/w", [DeleteTarget("b", False)]),
        ("[ -v a[PATH=0] ] && rm -rf b", "/w", [DeleteTarget("b", False)]),
        ("[[ -R a[PATH=0] ]]; rm -rf b", "/w", [DeleteTarget("b", False)]),
        ("test -t PATH=0; rm -rf b", "/w", [DeleteTarget("b", False)]),
        ("[ x=PATH ] && rm -rf b", "/w", [DeleteTarget("b", False)]),
        ('[ "$a" = "$b" ] && rm -rf b', "/w", [DeleteTarget("/w/b", True)]),
        ("test -f x && rm -rf x", "/w", [DeleteTarget("/w/x", True)]),
        ("echo a=b c[1] && rm -rf x", "/w", [DeleteTarget("/w/x", True)]),
        ("sudo -h other rm -rf x", "/w", [DeleteTarget("x", False)]),
        # zsh's directory stack and function table are assignable.
        ("pushd a && dirstack=/other && popd && rm -rf x", "/w", [DeleteTarget("x", False)]),
        (
            "typeset 'functions[foo]=builtin cd /other' && foo && rm -rf x",
            "/w",
            [DeleteTarget("x", False)],
        ),
        ("HOME=./h zsh -c 'rm -rf x'", "/w", [DeleteTarget("x", False)]),
        # Backslashes and odd whitespace are read differently by a shell.
        ("rm -rf x\\ && true", "/w", [DeleteTarget("x\\", False)]),
        ("rm -rf x\u00a0", "/w", [DeleteTarget("x", False)]),
        ("rm -rf 'x", "/w", [DeleteTarget("'x", False)]),
        ("sudo -u $WHO rm -rf x", "/w", [DeleteTarget("x", False)]),
        # A ``cd`` in a loop body reaches the ``rm`` written before it.
        (
            "for i in 1 2; do rm -rf x /abs; cd a; done",
            "/w",
            [DeleteTarget("x", False), DeleteTarget("/abs", False)],
        ),
        (
            "(cd sub && rm -rf a) && rm -rf b",
            "/w",
            [DeleteTarget("a", False), DeleteTarget("b", False)],
        ),
        ("cd sub | rm -rf a", "/w", [DeleteTarget("a", False)]),
        # A wrapper that runs the rm in another directory.
        (
            "env -C /tmp rm -rf x && rm y",
            "/w",
            [DeleteTarget("x", False), DeleteTarget("/w/y", True)],
        ),
        ("sudo -D /tmp rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("env --chdir=/tmp rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("env -iC /tmp rm -rf x", "/w", [DeleteTarget("x", False)]),
        ("env -C /tmp bash -c 'rm -rf x'", "/w", [DeleteTarget("x", False)]),
        ("git push && ls", "/w", []),
    ],
)
def test_resolve_delete_targets(
    command: str, cwd: str | None, expected: list[DeleteTarget]
) -> None:
    assert resolve_delete_targets(command, cwd) == expected


def _blast_radius_reason(command: str) -> str:
    event = {
        "type": "tool_call",
        "data": {"name": "sys_os_shell", "arguments": {"command": command}},
    }
    return blast_radius()(event, {})["reason"]


@pytest.mark.parametrize(
    ("command", "trigger"),
    [
        ("cd repo && npm test && git push origin main", "git push origin main"),
        ("rm -rf out\ngit push origin main", "rm -rf out"),
        ("ls  &&   terraform apply  ", "terraform apply"),
        ("ls && nohup rm -rf build", "nohup rm -rf build"),
        # The ``|`` of a ``>|`` redirection doesn't end the statement.
        ("ls && rm -rf x >| log", "rm -rf x >| log"),
    ],
)
def test_trigger_span_marks_the_statement_the_reason_names(command: str, trigger: str) -> None:
    span = blast_radius_trigger_span(command, _blast_radius_reason(command))
    assert span is not None
    assert command[span[0] : span[1]] == trigger


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        # One statement: nothing to single out.
        ("git push origin main", _blast_radius_reason("git push origin main")),
        # Quoting could hide a separator, so the reason names no position.
        ("echo 'a;b' && git push", _blast_radius_reason("echo 'a;b' && git push")),
        # Another policy's reason names no statement, so none is marked.
        ("cd /outside && git push", "working_dir: cd leaves the workspace"),
        ("cd repo && git push", None),
    ],
)
def test_trigger_span_is_omitted_unless_the_reason_names_it(
    command: str, reason: str | None
) -> None:
    assert blast_radius_trigger_span(command, reason) is None
