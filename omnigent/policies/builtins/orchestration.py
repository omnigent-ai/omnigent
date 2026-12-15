"""Bounds and blast-radius policies for the coding orchestrator.

Each public function is a :class:`FunctionPolicy` *factory*: it takes the
YAML ``factory_params`` as keyword arguments and returns an evaluator
callable ``fn(event[, config]) -> {"result": ..., "reason": ...}``.
The evaluators run runner-side at tool dispatch
(``omnigent/runner/policy.py``) and add no server routes.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, TypeAlias

from omnigent.policies.builtins._shell import (
    MAX_SHELL_NESTING,
    SHELL_INTERPRETERS,
    SHELL_TOOLS,
    UnsupportedShellSyntax,
    is_unresolved_invocation,
    real_invocation_tokens,
    split_command_segments,
    unwrap_shell_command,
)
from omnigent.policies.builtins.safety import NATIVE_WRITE_TOOLS

# Heterogeneous JSON-shaped maps — the V0 policy event + decision payloads.
_Json: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# A ready ALLOW decision (the common case — most tool calls pass).
_ALLOW: _Json = {"result": "ALLOW"}

_SPAWN_BOUNDS_STATE_KEY = "_policy_spawn_bounds_dispatches"


def _decision(result: str, reason: str) -> _Json:
    """
    Build a Service-Policies-V0 decision dict.

    :param result: One of ``"ALLOW"``, ``"DENY"``, ``"ASK"``.
    :param reason: Human-readable explanation surfaced to the user
        (shown on ASK prompts and DENY messages), e.g.
        ``"git push is gated; approve to proceed."``.
    :returns: A decision dict, e.g.
        ``{"result": "ASK", "reason": "..."}``.
    """
    return {"result": result, "reason": reason}


def _tool_call(event: _Json, tool_names: Collection[str]) -> _Json | None:
    """
    Return the args dict of a matching ``tool_call`` event, else ``None``.

    :param event: A V0 event dict with ``type`` and ``data`` keys. For a
        tool call, ``data`` is ``{"name": "<name>", "arguments": {...}}``.
    :param tool_names: Tool names this policy acts on, e.g.
        ``{"sys_os_write", "sys_os_edit"}``.
    :returns: The ``args`` dict when *event* is a ``tool_call`` for one
        of *tool_names*, otherwise ``None`` (caller should ALLOW).
    """
    if event.get("type") != "tool_call":
        return None
    data = event.get("data")
    if not isinstance(data, dict) or data.get("name") not in tool_names:
        return None
    args = data.get("arguments")
    return args if isinstance(args, dict) else {}


# Catastrophic, effectively-irreversible commands — always DENY. ``rm`` and
# ``git push`` are NOT here: a single regex missed split/long flag forms
# (``rm -r -f``, ``rm --recursive --force``), root children (``rm -rf /etc``),
# and force/delete refspecs (``git push origin +main`` / ``--delete``). They are
# classified by the flag/refspec-robust helpers below instead.
#
# Each rule pairs a pattern with a description of the operation it caught,
# used only to explain the decision on the approval prompt.
_PatternRule: TypeAlias = tuple[re.Pattern[str], Callable[[re.Match[str]], str]]
_DENY_RULES: tuple[_PatternRule, ...] = (
    (
        re.compile(r"\bgit\b.*\breset\s+--hard\s+\w+/"),  # hard-reset to a remote ref
        lambda _match: "git reset --hard to a remote ref discards local commits and changes",
    ),
)

# Outward / destructive but recoverable — ASK the human first.
_ASK_RULES: tuple[_PatternRule, ...] = (
    (
        re.compile(r"\bgh\s+(pr\s+merge|release|repo\s+delete)\b"),
        lambda match: f"gh {' '.join(match.group(1).split())} changes shared GitHub state",
    ),
    (
        re.compile(r"\b(kubectl|helm|terraform|databricks)\b.*\b(apply|deploy|destroy|delete)\b"),
        lambda match: f"{match.group(1)} {match.group(2)} can change deployed infrastructure",
    ),
)
_DENY_PATTERNS: tuple[re.Pattern[str], ...] = tuple(pattern for pattern, _ in _DENY_RULES)
_ASK_PATTERNS: tuple[re.Pattern[str], ...] = tuple(pattern for pattern, _ in _ASK_RULES)

# Statement / pipe separators understood by the best-effort splitter.
_STATEMENT_SEPARATOR_RE: re.Pattern[str] = re.compile(r"&&|\|\||[;|\n]")
# Longest command excerpt quoted in a decision reason; the card shows it all.
_REASON_EXCERPT_MAX_CHARS = 200

# Recursive-force ``rm`` of one of these (the directory itself) is catastrophic.
_RM_CRITICAL_DIRS: frozenset[str] = frozenset(
    {
        "/",
        "/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/var",
        "/boot",
        "/root",
        "/home",
        "/opt",
        "/dev",
        "/proc",
        "/sys",
    }
)
# Recursive-force ``rm`` of a path UNDER one of these system dirs is also
# catastrophic (system files). ``/home`` / ``/opt`` / ``/root`` are excluded: a
# path under them is scoped/recoverable and is gated at the ASK tier instead.
_RM_SYSTEM_PARENTS: frozenset[str] = frozenset(
    {"/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/var", "/boot", "/dev", "/proc", "/sys"}
)
# Common sudo options that consume the following argv token as their value.
_SUDO_VALUE_OPTS: frozenset[str] = frozenset(
    {
        "-C",
        "-D",
        "-g",
        "-h",
        "-p",
        "-R",
        "-r",
        "-T",
        "-t",
        "-U",
        "-u",
        "--chdir",
        "--chroot",
        "--close-from",
        "--command-timeout",
        "--group",
        "--host",
        "--other-user",
        "--prompt",
        "--role",
        "--type",
        "--user",
    }
)
_GIT_GLOBAL_VALUE_OPTS: frozenset[str] = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
)
_PUSH_SHORT_VALUE_OPTS: frozenset[str] = frozenset({"o"})
_ENV_ASSIGNMENT_RE: re.Pattern[str] = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
_SHELL_TOOLS: frozenset[str] = SHELL_TOOLS


def _quote_blind_statements(command: str) -> list[list[str]]:
    """
    Split a command line on ``;`` ``&&`` ``||`` ``|`` and newlines, ignoring quotes.

    Each piece is tokenized with :func:`shlex.split`, falling back to a
    whitespace split on a quoting error. Unlike the shared parser, this split
    still reaches text inside command substitutions, here-documents and quoted
    command strings (``watch "date; git push --force"``).

    :param command: A shell command string, e.g. ``"cd repo && rm -rf build"``.
    :returns: One token list per piece, e.g.
        ``[["cd", "repo"], ["rm", "-rf", "build"]]``.
    """
    statements = (_tokenize_statement(text) for text in _shell_statement_texts(command))
    return [argv for argv in statements if argv]


def _shell_statement_texts(command: str) -> list[str]:
    """
    Split a command line into its non-empty statement texts, in order.

    :param command: A shell command string, e.g. ``"cd repo && git push"``.
    :returns: The stripped statements, e.g. ``["cd repo", "git push"]``.
    """
    return [text for _start, _end, text in _shell_statement_spans(command)]


def _shell_statement_spans(command: str) -> list[tuple[int, int, str]]:
    """
    Split a command line like :func:`_shell_statement_texts`, keeping each statement's offsets.

    :param command: A shell command string, e.g. ``"cd repo && git push"``.
    :returns: ``(start, end, text)`` per non-empty statement, where
        ``command[start:end] == text``, e.g.
        ``[(0, 7, "cd repo"), (11, 19, "git push")]``.
    """
    spans: list[tuple[int, int, str]] = []
    piece_start = 0
    for separator in [*_STATEMENT_SEPARATOR_RE.finditer(command), None]:
        piece_end = separator.start() if separator is not None else len(command)
        piece = command[piece_start:piece_end]
        text = piece.strip()
        if text:
            start = piece_start + (len(piece) - len(piece.lstrip()))
            spans.append((start, start + len(text), text))
        if separator is not None:
            piece_start = separator.end()
    return spans


def _tokenize_statement(text: str) -> list[str]:
    """
    Tokenize one statement, falling back to a whitespace split.

    :param text: One statement, e.g. ``"git push origin main"``.
    :returns: Its tokens, e.g. ``["git", "push", "origin", "main"]``.
    """
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _interpreter_command_string(tokens: list[str]) -> tuple[str | None, bool] | None:
    """
    Resolve the ``-c`` command string of a shell interpreter and whether it runs.

    Shells take the command string from the first non-option operand, so
    ``bash -c -e '...'`` and ``bash -c -- '...'`` hide it after the flag. Options
    apply in order, so ``+n`` / ``+o noexec`` switch no-execute back off.
    Interactive shells ignore ``-n``, so ``i`` (or ``-o interactive``) never
    yields a syntax-only result; anything unclear is treated as executing.

    :param tokens: Resolved invocation tokens, e.g. ``["bash", "-n", "-c", "x"]``.
    :returns: ``None`` when *tokens* is not a shell interpreter. Otherwise
        ``(command string, syntax_only)``, where the string is ``None`` when the
        interpreter runs a script or stdin (``bash ./x.sh -c ...`` passes ``-c``
        to the script as an argument).
    """
    if tokens[0].rsplit("/", 1)[-1] not in SHELL_INTERPRETERS:
        return None
    noexec = interactive = has_c = False
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if tok in ("-o", "+o"):
            name = tokens[i + 1] if i + 1 < len(tokens) else ""
            if name == "noexec":
                noexec = tok[0] == "-"
            interactive = interactive or (tok[0] == "-" and name == "interactive")
            i += 2  # the option name is not an operand
            continue
        if tok in ("-O", "+O", "--rcfile", "--init-file"):
            i += 2
            continue
        if re.fullmatch(r"[-+][A-Za-z]+", tok):
            if "n" in tok:
                noexec = tok[0] == "-"
            interactive = interactive or (tok[0] == "-" and "i" in tok)
            has_c = has_c or (tok[0] == "-" and "c" in tok)
            i += 1
            continue
        if tok.startswith("--"):
            i += 1
            continue
        break
    if not has_c or i >= len(tokens):
        return None, False
    return tokens[i], noexec and not interactive


def _shell_statements(command: str, _depth: int = 0) -> list[list[str]]:
    """
    Best-effort split of a shell command line into per-statement token lists.

    Reuses the shared shell parser: statements are split on every unquoted
    separator (``;`` ``&`` ``&&`` ``||`` ``|`` newline, subshell parentheses),
    env-assignment and wrapper prefixes (``sudo``, ``env``, ``nohup`` ...) are
    stripped, the command head is reduced to its
    basename (``/bin/rm`` -> ``rm``), and ``bash -c`` / ``eval`` / ``env -S``
    bodies are unwrapped recursively up to ``MAX_SHELL_NESTING``. The
    :func:`_quote_blind_statements` split is always included as well, so syntax
    the shared parser skips (``$(...)``, here-documents) is classified no more
    leniently than by that split alone. This is a heuristic safety net against
    accidental or obvious damage, not a security boundary (that is sandboxing).

    :param command: A shell command string, e.g. ``"cd repo && rm -rf build"``.
    :param _depth: Internal recursion guard for nested shell wrappers.
    :returns: One token list per statement, e.g.
        ``[["cd", "repo"], ["rm", "-rf", "build"]]``.
    """
    statements = _quote_blind_statements(command)
    if _depth > MAX_SHELL_NESTING:
        return statements
    try:
        segments = split_command_segments(command)
    except UnsupportedShellSyntax as exc:
        segments = exc.completed_segments
    for segment in segments:
        try:
            argv = shlex.split(segment)
        except ValueError:
            argv = segment.split()
        statements.extend(_argv_statements(argv, _depth))
    return statements


def _argv_statements(argv: list[str], depth: int) -> list[list[str]]:
    """
    Classify one already-tokenized invocation, unwrapping what it really runs.

    Shell interpreters (``bash -c BODY``) and ``eval`` run source text, so the
    body is re-segmented. ``env -S STRING`` only splits STRING into argv, so
    ``&`` / ``;`` in it are literal words and it stays one invocation.

    :param argv: Tokens of one statement, e.g. ``["env", "-S", "rm -rf /etc"]``.
    :param depth: Recursion depth of the enclosing :func:`_shell_statements`.
    :returns: Token lists to classify, e.g. ``[["rm", "-rf", "/etc"]]``.
    """
    resolved = real_invocation_tokens(argv)
    while resolved and resolved[0] == "--":
        # ``nohup -- rm ...``: ``--`` only ends the wrapper's options.
        resolved = real_invocation_tokens(resolved[1:])
    # A leading option means a wrapper's own flags were not modelled; keep
    # the raw tokens so the sudo-aware prefix parsing below still applies.
    if not resolved or is_unresolved_invocation(resolved):
        resolved = argv
    if not resolved:
        return []
    parsed = _interpreter_command_string(resolved)
    if parsed is None:
        # Not an interpreter: ``eval`` / ``env -S`` still use the shared parser.
        inner = unwrap_shell_command(resolved)
        if inner is not None:
            if resolved[0].rsplit("/", 1)[-1] == "env":
                if depth > MAX_SHELL_NESTING:
                    return [[resolved[0].rsplit("/", 1)[-1], *resolved[1:]]]
                try:
                    split_argv = shlex.split(inner)
                except ValueError:
                    split_argv = inner.split()
                return _argv_statements(split_argv, depth + 1)
            return _shell_statements(inner, depth + 1)
    else:
        body, syntax_only = parsed
        if body is not None and not syntax_only:
            return _shell_statements(body, depth + 1)
    return [[resolved[0].rsplit("/", 1)[-1], *resolved[1:]]]


def _rm_target_is_catastrophic(target: str) -> bool:
    """
    Whether ``rm -rf`` of *target* would be catastrophic / irreversible.

    Catastrophic = root, the whole home dir, a top-level critical dir itself
    (:data:`_RM_CRITICAL_DIRS`), or any path under a system dir
    (:data:`_RM_SYSTEM_PARENTS`, e.g. ``/etc/...``). A scoped path under
    ``/home`` / ``/opt`` / ``/tmp`` or a relative path is NOT catastrophic here
    (recoverable / the worker's own tree) — those fall to the ASK tier.

    :param target: A single tokenized ``rm`` argument, e.g. ``"/etc"``,
        ``"~"``, ``"build"``.
    :returns: ``True`` if deleting *target* recursively is catastrophic.
    """
    norm = target.rstrip("/") or "/"
    if norm in ("~", "$HOME", "${HOME}"):
        return True
    if target == "/*" or target.startswith("/*"):
        return True
    if norm in _RM_CRITICAL_DIRS:
        return True
    if target.startswith("/"):
        top = "/" + target.lstrip("/").split("/", 1)[0]
        if top in _RM_SYSTEM_PARENTS:
            return True
    return False


def _skip_shell_assignments(argv: list[str], start: int) -> int:
    """
    Return the first index after leading shell-style env assignments.

    Shell statements may prefix a command with temporary environment variables,
    e.g. ``CI=1 git push ...``. Those tokens are not the command itself and
    should not hide the destructive command from classification.

    :param argv: One statement's tokens, e.g. ``["CI=1", "git", "push"]``.
    :param start: Index where assignment scanning begins, e.g. ``0``.
    :returns: The first non-assignment index at or after *start*.
    """
    i = start
    while i < len(argv) and _ENV_ASSIGNMENT_RE.fullmatch(argv[i]):
        i += 1
    return i


def _command_index_after_shell_prefixes(argv: list[str]) -> int:
    """
    Return the command index after env assignments and optional ``sudo``.

    Parses shell-style env assignments plus common sudo flags so
    ``CI=1 sudo -n rm ...`` and ``sudo -u root rm ...`` classify the underlying
    command the same way as bare ``rm ...``.

    :param argv: One statement's tokens, e.g. ``["sudo", "-n", "rm", "-rf", "/"]``.
    :returns: The argv index of the command after any supported prefixes.
    """
    i = _skip_shell_assignments(argv, 0)
    if i >= len(argv) or argv[i] != "sudo":
        return i
    i += 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return _skip_shell_assignments(argv, i + 1)
        if tok.startswith("--"):
            i += 2 if tok in _SUDO_VALUE_OPTS and "=" not in tok and i + 1 < len(argv) else 1
            continue
        if tok.startswith("-") and tok != "-":
            value_opt_pos = next(
                (pos for pos, opt in enumerate(tok[1:]) if f"-{opt}" in _SUDO_VALUE_OPTS),
                None,
            )
            if value_opt_pos is None:
                i += 1
                continue
            value_is_attached = value_opt_pos < len(tok[1:]) - 1
            i += 1 if value_is_attached else 2
            continue
        return _skip_shell_assignments(argv, i)
    return len(argv)


def _rm_severity(argv: list[str]) -> str | None:
    """
    Classify a single ``rm`` statement by blast radius (flag-form robust).

    Detects a recursive ``rm`` in any spelling — combined (``-rf``, ``-Rf``),
    short (``-r``), or long (``--recursive``) — and a leading ``sudo`` wrapper,
    which the previous single regex matched only narrowly. Recursion is the
    blast-radius signal (mass deletion); ``-f`` does not change the verdict
    (matching the prior policy, which gated recursion with force optional). A
    recursive ``rm`` of a catastrophic target (:func:`_rm_target_is_catastrophic`)
    is ``"DENY"``; of any other target it is ``"ASK"``. A non-recursive ``rm``
    (single-file delete) returns ``None``.

    :param argv: One statement's tokens, e.g. ``["rm", "-rf", "/etc"]``.
    :returns: ``"DENY"``, ``"ASK"``, or ``None``.
    """
    invocation = _rm_invocation(argv)
    if invocation is None:
        return None
    recursive, targets = invocation
    if not recursive:
        return None
    return "DENY" if any(_rm_target_is_catastrophic(t) for t in targets) else "ASK"


def _rm_invocation(argv: list[str]) -> tuple[bool, list[str]] | None:
    """
    Parse one ``rm`` statement into whether it recurses and what it deletes.

    :param argv: One statement's tokens, e.g. ``["sudo", "rm", "-rf", "--", "-x"]``.
    :returns: ``(recursive, targets)``, e.g. ``(True, ["-x"])``; ``None`` when
        the statement is not an ``rm``.
    """
    i = _command_index_after_shell_prefixes(argv)
    if i >= len(argv) or argv[i] != "rm":
        return None
    recursive = False
    targets: list[str] = []
    positional_only = False  # everything after a bare ``--`` is a filename, not a flag
    for tok in argv[i + 1 :]:
        if positional_only:
            targets.append(tok)
        elif tok == "--":
            positional_only = True
        elif tok == "--force":
            continue
        elif tok == "--recursive":
            recursive = True
        elif tok.startswith("-") and len(tok) > 1 and not tok.startswith("--"):
            recursive = recursive or "r" in tok[1:] or "R" in tok[1:]
        elif not tok.startswith("-"):
            targets.append(tok)
    return recursive, targets


def _push_short_option_is_destructive(token: str) -> bool:
    """
    Whether a bundled ``git push`` short option token force-pushes or deletes.

    Git accepts combined short options such as ``-uf`` and ``-df``. A short
    option that takes an attached value (currently ``-o`` / push-option) stops
    flag parsing for the rest of that token so values like ``-o=fast`` are not
    mistaken for force/delete flags.

    :param token: A short-option token from after ``git push``, e.g. ``"-uf"``.
    :returns: ``True`` if the token contains destructive ``-f`` or ``-d`` flags.
    """
    for opt in token[1:]:
        if opt in ("f", "d"):
            return True
        if opt in _PUSH_SHORT_VALUE_OPTS:
            return False
    return False


def _push_severity(argv: list[str]) -> str | None:
    """
    Classify a single ``git push`` statement by blast radius.

    A force-push (``--force`` / ``--force-with-lease`` / ``-f`` / a
    ``+``-prefixed refspec / ``--mirror``) or a remote-branch deletion
    (``--delete`` / ``--prune`` / ``-d`` / a ``:``-prefixed refspec) is
    irreversible → ``"DENY"``. Any other ``git push`` is outward → ``"ASK"``.
    The ``git`` subcommand is resolved past global options
    (``git -C <path> push …``) so ``"push"`` appearing as an argument value
    (e.g. a commit message) is not mistaken for the subcommand. Anything that
    is not a ``git push`` returns ``None``.

    :param argv: One statement's tokens, e.g.
        ``["git", "push", "origin", "+main"]``.
    :returns: ``"DENY"``, ``"ASK"``, or ``None``.
    """
    i = _command_index_after_shell_prefixes(argv)
    if i >= len(argv) or argv[i] != "git":
        return None
    j = i + 1
    while j < len(argv) and argv[j].startswith("-"):
        j += 2 if argv[j] in _GIT_GLOBAL_VALUE_OPTS and j + 1 < len(argv) else 1
    if j >= len(argv) or argv[j] != "push":
        return None
    for tok in argv[j + 1 :]:
        if tok.startswith("--force") or tok in ("--delete", "--mirror", "--prune"):
            return "DENY"
        if (
            tok.startswith("-")
            and not tok.startswith("--")
            and _push_short_option_is_destructive(tok)
        ):
            return "DENY"
        if len(tok) > 1 and tok[0] in "+:":  # +refspec (force) / :refspec (delete)
            return "DENY"
    return "ASK"


def _statement_operation(argv: list[str], text: str, severity: str) -> str | None:
    """
    Describe the operation that puts one statement in *severity*'s tier.

    :param argv: The statement's tokens, e.g. ``["git", "push", "-f"]``.
    :param text: The statement's raw text, e.g. ``"git push -f"``.
    :param severity: The tier being explained, ``"DENY"`` or ``"ASK"``.
    :returns: A short description, e.g. ``"git push publishes commits to a
        remote"``, or ``None`` when this statement is not in that tier.
    """
    deny = severity == "DENY"
    if _rm_severity(argv) == severity:
        return (
            "recursive rm of the root, home, or a system directory"
            if deny
            else "recursive rm deletes a directory tree"
        )
    if _push_severity(argv) == severity:
        return (
            "git push that force-updates or deletes remote refs"
            if deny
            else "git push publishes commits to a remote"
        )
    for pattern, describe in _DENY_RULES if deny else _ASK_RULES:
        match = pattern.search(text)
        if match is not None:
            return describe(match)
    return None


# Characters that can hide a statement separator inside one statement: quoting,
# subshells, comments and heredocs.
_QUOTING_CHARS = ("'", '"', "\\", "`", "(", "#", "<")


def _excerpt(text: str) -> str:
    """
    Quote a command excerpt for a reason, cut to a readable length.

    :param text: Command text, e.g. ``"git push origin main"``.
    :returns: Its ``repr``, e.g. ``"'git push origin main'"``; text past
        :data:`_REASON_EXCERPT_MAX_CHARS` is replaced by ``"…"``.
    """
    if len(text) > _REASON_EXCERPT_MAX_CHARS:
        text = text[: _REASON_EXCERPT_MAX_CHARS - 1] + "…"
    return repr(text)


def _explain_blast_radius(command: str, severity: str) -> str:
    """
    Explain which operation, and which statement, put *command* in a tier.

    Only explains a decision already made; it never changes it. The first
    statement in that tier is named; a pattern that only matched across
    statements is described against the whole command. An ``rm`` after a
    directory change also names the path it deletes from where the command starts.

    :param command: The full shell command, e.g. ``"cd r && git push"``.
    :param severity: The tier that decided, ``"DENY"`` or ``"ASK"``.
    :returns: e.g. ``"Operation: git push publishes commits to a remote.
        Triggered by statement 2 of 2: 'git push'."``; a DENY explanation
        says ``"Irreversible operation: ..."`` instead.
    """
    label = "Irreversible operation" if severity == "DENY" else "Operation"
    spans = _shell_statement_spans(command)
    for position, (_start, _end, text) in enumerate(spans, start=1):
        argv = _invocation_tokens(_tokenize_statement(text))
        operation = _statement_operation(argv, text, severity)
        if operation is None:
            continue
        if len(spans) == 1:
            return f"{label}: {operation}. Command: {_excerpt(text)}."
        if any(char in command for char in _QUOTING_CHARS):
            # Splitting ignores quoting, so a quoted separator would skew the count.
            return f"{label}: {operation}. Triggered by: {_excerpt(text)}."
        deleted = ""
        if _rm_severity(argv) == severity:
            preceding = [span[2] for span in spans[:position]]
            deleted = _deleted_paths_clause(preceding, tracks_cd=_cd_is_certain(command))
        return (
            f"{label}: {operation}. Triggered by statement {position} of "
            f"{len(spans)}: {_excerpt(text)}{deleted}."
        )
    for pattern, describe in _DENY_RULES if severity == "DENY" else _ASK_RULES:
        match = pattern.search(command)
        if match is not None:
            return f"{label}: {describe(match)}. Command: {_excerpt(command)}."
    return f"Command: {_excerpt(command)}."


# Most deleted paths a decision reason names; the approval card lists them all.
_REASON_MAX_PATHS = 3


def _deleted_paths_clause(texts: list[str], *, tracks_cd: bool) -> str:
    """
    Name the paths the last of *texts* deletes, when a directory change came before it.

    :param texts: Statements up to and including an ``rm``, e.g. ``["cd tmp", "rm -rf x"]``.
    :param tracks_cd: Whether a ``cd`` carries over to later statements.
    :returns: e.g. ``", which deletes 'tmp/x' (relative to where the command
        starts)"``, or ``", after 'cd $DIR'"`` when the directory can't be
        followed; ``""`` when no ``cd`` / ``pushd`` / ``popd`` came first.
    """
    statements = [_tokenize_statement(text) for text in texts]
    changes = [
        text
        for text, argv in zip(texts[:-1], statements, strict=False)
        if _directory_command(_invocation_tokens(_statement_words(argv)[1]))
    ]
    if not changes:
        return ""
    (_known, directory), targets = _walk_statements(statements, None, tracks_cd=tracks_cd)[-1]
    if not targets:
        return ""
    if directory is None:
        # Where the rm runs isn't known, so name the directory changes instead.
        return ", after " + ", ".join(_excerpt(text) for text in changes)
    named = ", ".join(_excerpt(target.path) for target in targets[:_REASON_MAX_PATHS])
    if len(targets) > _REASON_MAX_PATHS:
        named += f" and {len(targets) - _REASON_MAX_PATHS} more"
    relative = any(not target.path.startswith("/") for target in targets)
    return f", which deletes {named}" + (
        " (relative to where the command starts)" if relative else ""
    )


# A path the server can't resolve: variables, command substitution, globs,
# brace expansion, or a home directory (``~``, ``~user``).
_UNRESOLVED_PATH_RE: re.Pattern[str] = re.compile(r"[$`*?\[{]|^~")
# A ``cd`` may not apply to later statements: it runs in a subshell, pipeline or
# background job, or a later statement runs even when it failed (``;``, ``||``).
_UNCERTAIN_CD_RE: re.Pattern[str] = re.compile(r"[()`;\n|]|(?<!&)&(?!&)")
# ``cd`` / ``pushd`` options that take no value.
_CD_FLAGS: frozenset[str] = frozenset({"-L", "-P", "-e", "-@", "-n"})
_DIRECTORY_COMMANDS: frozenset[str] = frozenset({"cd", "pushd", "popd"})
# Words that open a compound command: what follows may run conditionally or repeatedly.
_SHELL_KEYWORDS: frozenset[str] = frozenset(
    {"if", "then", "elif", "else", "while", "until", "do", "for", "case", "!", "{", "time"}
)
# A redirection operator, alone (``>``) or with its target attached (``2>/dev/null``).
_REDIRECTION_RE: re.Pattern[str] = re.compile(r"(\d*|&)(>>|>\||>&|<<<|<<|<>|<&|>|<)")
# Wrapper options that run the command in another directory (``env -C``, ``sudo -D``).
_CHDIR_OPTION_RE: re.Pattern[str] = re.compile(r"-[A-Za-z]*[CD].*|--chdir(=.*)?")
# Most delete targets listed on an approval card.
DELETE_TARGETS_MAX_COUNT = 50


@dataclass(frozen=True)
class DeleteTarget:
    """
    A path an ``rm`` in a shell command deletes, shown on its approval card.

    :param path: The absolute path when resolved, e.g. ``"/work/repo/build"``;
        otherwise the best known form, e.g. ``"tmp/build"`` (relative to an
        unknown starting directory) or ``"$OUT/build"`` as written.
    :param resolved: Whether *path* is exactly the absolute path deleted.
    """

    path: str
    resolved: bool


# A working directory while walking a command: ``(known, path)``. Known means an
# absolute path; otherwise *path* is relative to an unknown start, or ``None``.
_Directory: TypeAlias = tuple[bool, str | None]
_UNKNOWN_DIRECTORY: _Directory = (False, None)


def resolve_delete_targets(command: str, cwd: str | None) -> list[DeleteTarget]:
    """
    List the paths every ``rm`` in *command* deletes, applying ``cd`` / ``pushd`` / ``popd``.

    Display only: a best-effort reading of the command that never feeds a
    policy decision. A path with a variable, glob, home directory or command
    substitution, or one after a directory change the walk can't follow, is
    reported unresolved.

    :param command: A shell command, e.g. ``"cd tmp && rm -rf build"``.
    :param cwd: The absolute directory the command starts in, e.g.
        ``"/work/repo"``; ``None`` when unknown.
    :returns: e.g. ``[DeleteTarget("/work/repo/tmp/build", True)]``.
    """
    start: _Directory = (
        (True, posixpath.normpath(cwd))
        if isinstance(cwd, str) and cwd.startswith("/")
        else (False, "")
    )
    return [
        target for targets in _delete_targets_by_statement(command, start, 0) for target in targets
    ]


def _delete_targets_by_statement(
    command: str, start: _Directory, depth: int
) -> list[list[DeleteTarget]]:
    """
    Resolve each statement's ``rm`` targets, quote-aware where the shared parser can split.

    :param command: A shell command, e.g. ``"cd tmp; rm x"``.
    :param start: The directory the command starts in.
    :param depth: Nesting of ``bash -c`` / ``eval`` bodies walked so far.
    :returns: One target list per statement.
    """
    try:
        segments = split_command_segments(command)
    except UnsupportedShellSyntax:
        # Command substitution or a here-document: fall back to the plain split
        # and stop following directory changes.
        return _statement_delete_targets(
            _quote_blind_statements(command), start, tracks_cd=False, depth=depth
        )
    statements = [_tokenize_statement(segment) for segment in segments]
    return _statement_delete_targets(
        statements, start, tracks_cd=_cd_is_certain(command), depth=depth
    )


def _cd_is_certain(command: str) -> bool:
    """Whether each ``cd`` in *command* applies to the statements after it (``cd x && rm y``)."""
    return _UNCERTAIN_CD_RE.search(command) is None


def _statement_delete_targets(
    statements: list[list[str]],
    start: _Directory | None,
    *,
    tracks_cd: bool,
    depth: int = 0,
) -> list[list[DeleteTarget]]:
    """
    Resolve each tokenized statement's ``rm`` targets; see :func:`_walk_statements`.

    :returns: One target list per statement, e.g. ``[[], [DeleteTarget("tmp/x", False)]]``.
    """
    walked = _walk_statements(statements, start, tracks_cd=tracks_cd, depth=depth)
    return [targets for _directory, targets in walked]


def _walk_statements(
    statements: list[list[str]],
    start: _Directory | None,
    *,
    tracks_cd: bool,
    depth: int = 0,
) -> list[tuple[_Directory, list[DeleteTarget]]]:
    """
    Walk tokenized statements in order, following directory changes, and resolve ``rm`` targets.

    :param statements: e.g. ``[["cd", "tmp"], ["rm", "-rf", "x"]]``.
    :param start: The starting directory; ``None`` means unknown, with relative
        paths kept relative to it.
    :param tracks_cd: Whether directory changes carry over between statements.
    :param depth: Nesting of ``bash -c`` / ``eval`` bodies walked so far.
    :returns: Per statement, the directory it runs in and its targets, e.g.
        ``[((False, ""), []), ((False, "tmp"), [DeleteTarget("tmp/x", False)])]``.
    """
    directory: _Directory = start if start is not None else (False, "")
    stack: list[_Directory] = []
    per_statement: list[tuple[_Directory, list[DeleteTarget]]] = []
    for argv in statements:
        keywords, words = _statement_words(argv)
        invocation = _invocation_tokens(words)
        change = _directory_command(invocation)
        if change is not None:
            directory = (
                _change_directory(directory, stack, *change)
                if tracks_cd and not keywords
                else _UNKNOWN_DIRECTORY
            )
            per_statement.append((directory, []))
            continue
        if any(token in _DIRECTORY_COMMANDS for token in argv):
            # A directory change this walk can't read; later paths can't be trusted.
            directory = _UNKNOWN_DIRECTORY
        wrapper = words[: len(words) - len(invocation)]
        # ``env -C dir ...`` / ``sudo -D dir ...`` run in another directory.
        here = (
            _UNKNOWN_DIRECTORY
            if any(_CHDIR_OPTION_RE.fullmatch(token) for token in wrapper)
            else directory
        )
        body = _wrapped_command(invocation)
        if body is not None and depth < MAX_SHELL_NESTING:
            # A ``bash -c`` / ``eval`` body starts where the wrapper runs; its own
            # directory changes stay inside it.
            nested = _delete_targets_by_statement(body, here, depth + 1)
            per_statement.append((directory, [target for targets in nested for target in targets]))
            continue
        rm = _rm_invocation(invocation)
        operands = _without_redirections(rm[1]) if rm is not None else []
        per_statement.append((directory, [_delete_target(here, operand) for operand in operands]))
    return per_statement


def _statement_words(argv: list[str]) -> tuple[int, list[str]]:
    """
    Strip the compound-command keywords and ``builtin`` / ``command`` before a statement's command.

    :param argv: e.g. ``["then", "cd", "/tmp"]`` or ``["builtin", "cd", "x"]``.
    :returns: How many keywords led it (a statement after one may not run, or
        may run repeatedly) and the remaining words, e.g. ``(1, ["cd", "/tmp"])``.
    """
    keywords = 0
    while keywords < len(argv) and argv[keywords] in _SHELL_KEYWORDS:
        keywords += 1
    words = argv[keywords:]
    if words[:1] in (["builtin"], ["command"]) and words[1:2] and words[1] in _DIRECTORY_COMMANDS:
        words = words[1:]
    return keywords, words


def _change_directory(
    directory: _Directory, stack: list[_Directory], head: str, operands: list[str]
) -> _Directory:
    """
    Apply one ``cd`` / ``pushd`` / ``popd`` to the walk's directory and stack.

    :param directory: The directory before it, e.g. ``(True, "/work")``.
    :param stack: The ``pushd`` stack, updated in place.
    :param head: ``"cd"``, ``"pushd"`` or ``"popd"``.
    :param operands: Its operands, e.g. ``["tmp"]``.
    :returns: The directory after it; unknown for forms the walk doesn't follow
        (``cd -``, ``cd`` alone, ``pushd +1``, ``popd +1``).
    """
    if head == "popd":
        return stack.pop() if stack and not operands else _UNKNOWN_DIRECTORY
    if head == "pushd":
        stack.append(directory)
    if len(operands) != 1 or re.fullmatch(r"[-+]\d*", operands[0]) or not operands[0]:
        return _UNKNOWN_DIRECTORY
    return _join_directory(directory, operands[0])


def _without_redirections(operands: list[str]) -> list[str]:
    """
    Drop redirections and empty words from ``rm`` operands.

    :param operands: e.g. ``["build", "2>/dev/null", ">", "log"]``.
    :returns: e.g. ``["build"]``.
    """
    kept: list[str] = []
    skip_next = False
    for operand in operands:
        if skip_next:
            skip_next = False
            continue
        redirection = _REDIRECTION_RE.match(operand)
        if redirection is not None:
            # A bare operator's target is the next word.
            skip_next = redirection.end() == len(operand)
            continue
        if operand:
            kept.append(operand)
    return kept


def _has_redirection(operand: str) -> bool:
    """Whether *operand* may hold an attached redirection, e.g. ``x>log``."""
    return "<" in operand or ">" in operand


def _invocation_tokens(argv: list[str]) -> list[str]:
    """
    Reduce a statement to the command it runs, past env assignments and wrappers.

    :param argv: e.g. ``["sudo", "rm", "-rf", "x"]``.
    :returns: e.g. ``["rm", "-rf", "x"]``; *argv* itself when no wrapper applies.
    """
    resolved = real_invocation_tokens(argv)
    while resolved and resolved[0] == "--":
        resolved = real_invocation_tokens(resolved[1:])
    if not resolved or is_unresolved_invocation(resolved):
        return argv
    return resolved


def _directory_command(argv: list[str]) -> tuple[str, list[str]] | None:
    """
    Parse a ``cd`` / ``pushd`` / ``popd`` statement.

    :param argv: e.g. ``["cd", "-P", "--", "tmp"]``.
    :returns: The command and its operands, e.g. ``("cd", ["tmp"])``; ``None``
        for any other statement.
    """
    index = _skip_shell_assignments(argv, 0)
    if index >= len(argv) or argv[index] not in ("cd", "pushd", "popd"):
        return None
    operands: list[str] = []
    options_done = False
    for token in argv[index + 1 :]:
        if not options_done and token == "--":
            options_done = True
        elif not options_done and token in _CD_FLAGS:
            continue
        else:
            operands.append(token)
    return argv[index], operands


def _wrapped_command(argv: list[str]) -> str | None:
    """
    Return the command string a ``bash -c`` / ``eval`` / ``env -S`` statement runs.

    :param argv: e.g. ``["bash", "-c", "cd x && rm -rf y"]``.
    :returns: e.g. ``"cd x && rm -rf y"``; ``None`` when it runs none, or only
        checks syntax (``bash -n -c ...``).
    """
    if not argv:
        return None
    parsed = _interpreter_command_string(argv)
    if parsed is not None:
        body, syntax_only = parsed
        return None if syntax_only else body
    return unwrap_shell_command(argv)


def _join_directory(directory: _Directory, path: str) -> _Directory:
    """
    Apply *path* to *directory*, as ``cd`` or a relative ``rm`` operand would.

    :param directory: e.g. ``(True, "/work")``.
    :param path: e.g. ``"tmp/../build"``.
    :returns: e.g. ``(True, "/work/build")``; unknown when *path* can't be resolved.
    """
    if _UNRESOLVED_PATH_RE.search(path):
        return _UNKNOWN_DIRECTORY
    if path.startswith("/"):
        return True, posixpath.normpath(path)
    known, current = directory
    if current is None:
        return _UNKNOWN_DIRECTORY
    return known, posixpath.normpath(posixpath.join(current, path))


def _delete_target(directory: _Directory, operand: str) -> DeleteTarget:
    """
    Resolve one ``rm`` operand against the current directory.

    :param directory: e.g. ``(True, "/work/tmp")``.
    :param operand: e.g. ``"build"``.
    :returns: e.g. ``DeleteTarget("/work/tmp/build", True)``.
    """
    known, path = _join_directory(directory, operand)
    if path is None or _has_redirection(operand):
        return DeleteTarget(operand, False)
    return DeleteTarget(path, known)


def blast_radius_trigger_span(command: str, reason: object) -> tuple[int, int] | None:
    """
    Locate the statement a :func:`blast_radius` reason names, for highlighting.

    Display only: the span is given only when *reason* names that statement
    by number, so the highlight always matches the reason the card shows.

    :param command: e.g. ``"npm test && git push origin main"``.
    :param reason: The decision's reason, e.g. ``"... Triggered by statement
        2 of 2: 'git push origin main'."``.
    :returns: ``(start, end)`` offsets into *command* of that statement, e.g.
        ``(12, 32)``; ``None`` when the reason names no statement of it.
    """
    if not isinstance(reason, str) or any(char in command for char in _QUOTING_CHARS):
        return None
    spans = _shell_statement_spans(command)
    for position, (start, end, text) in enumerate(spans, start=1):
        named = f"Triggered by statement {position} of {len(spans)}: {_excerpt(text)}"
        if len(spans) > 1 and named in reason:
            return start, end
    return None


def blast_radius(
    *,
    gate_pushes: bool = True,
    risky_action: str = "ASK",
    deny_reason: str = "Blocked by the blast-radius policy.",
) -> Callable[[_Json, _Json], _Json]:
    """
    Factory: gate high-blast-radius shell commands by reversibility.

    Catastrophic, irreversible commands (force-push, ``rm -rf /``,
    hard-reset to a remote ref) are DENIED. Outward or destructive but
    recoverable commands (``git push``, ``gh pr merge``, ``rm -rf`` of a
    path, infra deploy/destroy) return ``risky_action``. Everything else
    — reads, tests, edits, and local git (commit / merge / worktree) — is
    ALLOWED. ASK and DENY reasons name the triggering operation and, for a
    compound command, the statement that triggered it. Only ``command`` is
    read: an agent-written ``description`` never affects the decision.

    :param gate_pushes: When ``True`` (default), recoverable-but-outward
        commands return ``risky_action``. When ``False`` only the
        catastrophic DENY set is enforced — use only for trusted
        unattended batch runs.
    :param risky_action: Verdict for recoverable-but-outward commands:
        ``"ASK"`` (default) or ``"DENY"``.
    :param deny_reason: Reason text surfaced on a DENY decision.
    :returns: An evaluator ``fn(event, config)`` returning a V0 decision.
    :raises ValueError: If ``risky_action`` is not ``"ASK"`` or ``"DENY"``.
    """
    normalized_risky_action = risky_action.strip().upper()
    if normalized_risky_action not in {"ASK", "DENY"}:
        raise ValueError(
            f"blast_radius: risky_action must be 'ASK' or 'DENY', got {risky_action!r}"
        )

    def _evaluate(event: _Json, config: _Json) -> _Json:  # noqa: ARG001
        """
        Classify a ``sys_os_shell`` command by blast radius.

        :param event: V0 ``tool_call`` event for ``sys_os_shell``.
        :param config: Runtime config dict (unused; bounds come from the
            factory params).
        :returns: ALLOW / ASK / DENY decision dict.
        """
        # Native harnesses use different names for the same command-shaped
        # shell tool; all are normalized to a ``command`` argument.
        args = _tool_call(event, _SHELL_TOOLS)
        if args is None:
            return _ALLOW
        command = args.get("command")
        # A Bash / sys_os_shell call always carries a string ``command`` by
        # contract; a non-str is a malformed payload no pattern can classify, so
        # there is nothing to gate.
        if not isinstance(command, str):
            return _ALLOW
        # rm + git push are classified by flag/refspec-robust helpers (a regex
        # missed split/long rm flags, root children, and force/delete refspecs);
        # the remaining regex patterns cover git-reset / gh / infra tools.
        statements = _shell_statements(command)
        severities = {
            sev for stmt in statements for sev in (_rm_severity(stmt), _push_severity(stmt))
        }
        # The decision reads only ``command``; the explanation is built after
        # the tier is chosen, so it can never change the verdict.
        if "DENY" in severities or any(p.search(command) for p in _DENY_PATTERNS):
            explanation = _explain_blast_radius(command, "DENY")
            return _decision("DENY", f"{deny_reason} {explanation}")
        if gate_pushes and ("ASK" in severities or any(p.search(command) for p in _ASK_PATTERNS)):
            explanation = _explain_blast_radius(command, "ASK")
            reason = (
                "High-blast-radius command needs approval."
                if normalized_risky_action == "ASK"
                else deny_reason
            )
            return _decision(normalized_risky_action, f"{reason} {explanation}")
        return _ALLOW

    return _evaluate


def spawn_bounds(
    *,
    max_dispatches_per_turn: int = 5,
    dispatch_tools: tuple[str, ...] = ("sys_session_send",),
) -> Callable[[_Json], _Json]:
    """
    Factory: cap how many workers the orchestrator may dispatch per turn.

    Counts the *dispatch_tools* tool calls within a single orchestrator turn
    and DENIES once *max_dispatches_per_turn* is exceeded, forcing fan-out in
    bounded waves rather than an unbounded fleet. The count is persisted in
    ``session_state`` because the deployed server rebuilds its policy engine
    for every tool call. Every request-phase event resets the persisted count
    — that is each inbound user-role message, including a sub-agent wake
    notice — so a wave collected by a wake gets a fresh budget. The closure
    remains the runner-local fallback, reset through ``reset_turn``.

    :param max_dispatches_per_turn: Maximum worker dispatches allowed in one
        turn, e.g. ``5``.
    :param dispatch_tools: Tool names that count as a worker dispatch, e.g.
        ``("sys_session_send",)``. A YAML list is accepted (coerced to a set).
    :returns: A stateful evaluator ``fn(event)`` carrying a ``reset_turn``
        attribute, returning a V0 decision dict.
    """
    counted = set(dispatch_tools)
    state = {"count": 0}

    def _evaluate(event: _Json) -> _Json:
        """
        Count and bound worker dispatches in the current turn.

        :param event: V0 event; a dispatch is a ``tool_call`` whose
            ``data["name"]`` is one of *dispatch_tools*.
        :returns: ALLOW, or DENY once the per-turn cap is exceeded.
        """
        if event.get("type") == "request":
            state["count"] = 0
            return {
                "result": "ALLOW",
                "state_updates": [
                    {"key": _SPAWN_BOUNDS_STATE_KEY, "action": "set", "value": 0},
                ],
            }
        if _tool_call(event, counted) is None:
            return _ALLOW
        session_state = event.get("session_state") or {}
        persisted = session_state.get(_SPAWN_BOUNDS_STATE_KEY, 0)
        persisted_count = persisted if isinstance(persisted, int) else 0
        # A fresh server engine starts the closure at 0 and reads the
        # persisted count; the runner gate has no session_state and keeps
        # counting in the closure. max() serves both without double counting.
        state["count"] = max(state["count"], persisted_count) + 1
        result: _Json = (
            _decision(
                "DENY",
                f"Exceeded {max_dispatches_per_turn} worker dispatches this turn; "
                "fan out in waves (collect the running batch before dispatching more).",
            )
            if state["count"] > max_dispatches_per_turn
            else {"result": "ALLOW"}
        )
        # Increment rather than set: an ASK from another policy defers this
        # write until approval, and replaying an absolute count would wind
        # back the dispatches counted in between.
        result["state_updates"] = [
            {"key": _SPAWN_BOUNDS_STATE_KEY, "action": "increment", "value": 1},
        ]
        return result

    def reset_turn() -> None:
        """
        Reset the closure's per-turn dispatch counter at each turn boundary.

        Clears only the runner-local closure; the persisted count in
        ``session_state`` is reset by the request-phase event instead.

        :returns: ``None``.
        """
        state["count"] = 0

    # FunctionPolicy looks for this attribute to reset per-turn state.
    _evaluate.reset_turn = reset_turn  # type: ignore[attr-defined]
    return _evaluate


def headless_subagent_purpose_guard(
    *,
    allowed_purposes: tuple[str, ...] = ("implement", "review", "explore", "search"),
    deny_reason: str = (
        "Every sys_session_send must declare what kind of work it is. Set "
        "args.purpose to one of `implement` (write product code — any code "
        "change, however small), `review` (judge a diff against its contract), "
        "or `explore` / `search` (read-only investigation). All sub-agents "
        "(`claude_code`, `codex`, `pi`) accept all of these."
    ),
) -> Callable[[_Json], _Json]:
    """
    Factory: require every ``sys_session_send`` to declare its ``args.purpose``.

    The orchestrator delegates all work through sub-agents, so each dispatch must be
    tagged with an explicit ``args.purpose`` drawn from *allowed_purposes*.
    The policy fails loud on an unmarked or out-of-set purpose, keeping
    dispatches intentional rather than letting the model spawn a sub-agent
    with no declared role.

    :param allowed_purposes: Explicit ``args.purpose`` values accepted for a
        sub-agent dispatch, e.g. ``"review"`` or ``"implement"``.
    :param deny_reason: Human-facing reason returned on DENY.
    :returns: An evaluator ``fn(event)`` returning DENY for unmarked or
        out-of-set ``sys_session_send`` calls.
    """
    allowed = set(allowed_purposes)

    def _evaluate(event: _Json) -> _Json:
        """
        Deny unmarked or disallowed sub-agent dispatches.

        :param event: V0 ``tool_call`` event for ``sys_session_send``.
        :returns: ALLOW when ``args.purpose`` is allowed, DENY otherwise.
        """
        args = _tool_call(event, {"sys_session_send"})
        if args is None:
            return _ALLOW
        child_args = args.get("args")
        if not isinstance(child_args, dict):
            return _decision("DENY", f"{deny_reason} Missing object args with purpose.")
        purpose = child_args.get("purpose")
        if not isinstance(purpose, str) or purpose not in allowed:
            return _decision(
                "DENY",
                f"{deny_reason} Set args.purpose to one of {sorted(allowed)!r} "
                "when this is a legitimate sub-agent task.",
            )
        return _ALLOW

    return _evaluate


def worktree_guard(
    *,
    allowed_root: str = ".worktrees",
    deny_reason: str = "Worker writes must stay inside its worktree.",
) -> Callable[[_Json, _Json], _Json]:
    """
    Factory: confine a worker's file writes to its worktree subtree.

    DENIES ``sys_os_write`` / ``sys_os_edit`` whose ``path`` is absolute
    or escapes upward (a ``..`` segment) — what a worker would do to write
    outside *allowed_root*. Relative in-tree paths are ALLOWED. Workers run
    with their worktree as cwd, so legitimate edits are always relative and
    in-tree; this catches escapes. Intended for the (unsandboxed)
    implementer worker specs, not the orchestrator.

    :param allowed_root: The worktree root workers are confined to, e.g.
        ``".worktrees"``. Used only in the deny message.
    :param deny_reason: Reason text surfaced on a DENY decision.
    :returns: An evaluator ``fn(event, config)`` returning a V0 decision.
    """

    # Match Omnigent built-in OS write/edit, every Claude/Codex native write
    # tool (surfaced via the PreToolUse hook), and Pi's native lowercase
    # write/edit (surfaced via the pi ``tool_call`` hook). Pi uses the same
    # ``path`` argument key as the Omnigent tools, so no Pi-specific arg
    # branch is needed below.
    _write_tools = NATIVE_WRITE_TOOLS | {"sys_os_write", "sys_os_edit", "write", "edit"}

    def _evaluate(event: _Json, config: _Json) -> _Json:  # noqa: ARG001
        """
        Reject worker file writes that escape the worktree subtree.

        :param event: V0 ``tool_call`` event for ``sys_os_write`` /
            ``sys_os_edit`` / Claude native ``Write`` / ``Edit``.
        :param config: Runtime config dict (unused).
        :returns: DENY on an absolute or ``..``-escaping path, else ALLOW.
        """
        args = _tool_call(event, _write_tools)
        if args is None:
            return _ALLOW
        # Omnigent tools use ``path``; Claude native tools use ``file_path``,
        # except NotebookEdit which uses ``notebook_path``. Check EVERY
        # path-like argument present, not the first truthy one: a decoy
        # in-tree ``path`` alongside an escaping ``notebook_path`` (or
        # ``file_path``) must still DENY, since the tool acts on its own
        # canonical key regardless of what else rides in the payload.
        paths = [
            value
            for key in ("path", "file_path", "notebook_path")
            if isinstance(value := args.get(key), str)
        ]
        for path in paths:
            # Backslashes are not valid in POSIX paths and could confuse
            # downstream processing into treating them as separators, slipping a
            # ``..\\`` past the split-on-'/' traversal check.
            if "\\" in path:
                return _decision("DENY", f"{deny_reason} (outside {allowed_root}/: {path!r})")
            # posixpath, NOT os.path: the tool contract is POSIX-shaped, and
            # ntpath.normpath rewrites "/" to "\", which makes the leading-"/" test
            # below inert on a Windows runner (absolute paths would ALLOW there).
            # normpath collapses ``..``/``.``/repeated slashes and pushes every
            # upward traversal to the front, so a single startswith catches every
            # escape form (e.g. "a/../../escape" → "../../escape").
            normalized = posixpath.normpath(path)
            if normalized.startswith(("/", "~", "..")):
                return _decision("DENY", f"{deny_reason} (outside {allowed_root}/: {path!r})")
            # A drive-qualified path ("C:/Windows/x") is absolute on Windows but
            # reads as an ordinary relative dir named "C:" to posixpath, so the test
            # above misses it. Checked on the NORMALIZED path, not the raw one:
            # normpath strips a leading "./" (and collapses "a/../C:/..."), which
            # would otherwise hide the drive letter from a raw-string check. UNC
            # ("//server/share") keeps its leading slashes and is caught above.
            # ASCII-only: Windows drives are [A-Za-z], but str.isalpha() is
            # Unicode-aware and would also reject a relative dir named e.g. "Ω:".
            drive = normalized[:1]
            if drive.isascii() and drive.isalpha() and normalized[1:2] == ":":
                return _decision("DENY", f"{deny_reason} (outside {allowed_root}/: {path!r})")
        return _ALLOW

    return _evaluate


def read_only_os(
    *,
    deny_reason: str = (
        "This agent is report-only: it may read files and run shell, but never "
        "write or edit them. Describe the change in your report instead of applying it."
    ),
) -> Callable[[_Json, _Json], _Json]:
    """
    Factory: deny every file-mutating tool call (report-only agents).

    DENIES ``sys_os_write`` / ``sys_os_edit`` and the Claude/Codex/Pi native
    ``Write`` / ``Edit`` / ``MultiEdit`` / ``NotebookEdit`` aliases. Reads, searches, and shell
    commands are left untouched — pair with :func:`blast_radius` to also bound
    shell blast radius. Use on agents whose contract is to investigate and
    report, never to change code (e.g. a security reviewer and its read-only
    sub-agents): unlike prompt discipline alone, an accidental ``sys_os_edit``
    is refused at the policy layer.

    :param deny_reason: Reason text surfaced on a DENY decision.
    :returns: An evaluator ``fn(event, config)`` returning DENY for any
        write/edit tool call, ALLOW otherwise.
    """

    # Match Omnigent built-in OS write/edit, every Claude/Codex native write
    # tool, and Pi's native lowercase write/edit — the same tool set
    # worktree_guard gates, so the two write policies stay in lockstep.
    write_tools = NATIVE_WRITE_TOOLS | {"sys_os_write", "sys_os_edit", "write", "edit"}

    def _evaluate(event: _Json, config: _Json) -> _Json:  # noqa: ARG001
        """
        Deny any file-mutating tool call.

        :param event: V0 ``tool_call`` event.
        :param config: Runtime config dict (unused).
        :returns: DENY for a write/edit tool, ALLOW otherwise.
        """
        if _tool_call(event, write_tools) is None:
            return _ALLOW
        return _decision("DENY", deny_reason)

    return _evaluate


# ── Registry ─────────────────────────────────────────────────────────────────

POLICY_REGISTRY: list[dict[str, object]] = [
    {
        "handler": "omnigent.policies.builtins.orchestration.blast_radius",
        "kind": "factory",
        "name": "Block Dangerous Shell Commands",
        "description": "Allows safe shell commands, applies a configurable ASK or DENY action "
        "to recoverable risky commands, and always denies catastrophic commands such as "
        "force-push or rm -rf /. Supports Omnigent, Claude/Codex, Cursor, Pi, Hermes, and Goose.",
        "params_schema": {
            "type": "object",
            "properties": {
                "gate_pushes": {
                    "type": "boolean",
                    "description": "Controls recoverable risky commands such as ordinary pushes, "
                    "scoped recursive deletes, PR merges, and deployments. True applies "
                    "risky_action; false allows them without prompting. Catastrophic commands "
                    "are always denied.",
                    "default": True,
                },
                "risky_action": {
                    "type": "string",
                    "enum": ["ASK", "DENY"],
                    "description": "Action when gate_pushes is true: ASK prompts the user before "
                    "running the command; DENY blocks it immediately. This setting never "
                    "weakens catastrophic-command denial.",
                    "default": "ASK",
                },
                "deny_reason": {
                    "type": "string",
                    "description": "Message shown when the policy returns DENY, including "
                    "catastrophic commands and recoverable commands blocked by "
                    "risky_action=DENY.",
                    "default": "Blocked by the blast-radius policy.",
                },
            },
        },
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.spawn_bounds",
        "kind": "factory",
        "name": "Limit Sub-Agent Dispatches Per Turn",
        "description": "Limits the number of sub-agent dispatches per turn "
        "to prevent runaway fan-out",
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.headless_subagent_purpose_guard",
        "kind": "factory",
        "name": "Require Purpose on Sub-Agent Dispatches",
        "description": "Requires every sub-agent dispatch to declare a purpose "
        "(implement, review, explore, search)",
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.worktree_guard",
        "kind": "factory",
        "name": "Restrict Writes to Git Worktree",
        "description": "Blocks file writes (sys_os_write/edit, Claude/Codex native "
        "Write/Edit/MultiEdit/NotebookEdit, and Pi native write/edit) outside the worker's "
        "git worktree to prevent cross-branch contamination",
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.read_only_os",
        "kind": "factory",
        "name": "Report-Only (Deny File Writes)",
        "description": "Denies every file-mutating tool (sys_os_write/edit, Claude/Codex "
        "native Write/Edit/MultiEdit/NotebookEdit, and Pi native write/edit) so a "
        "report-only agent can read and run shell but never change code",
    },
]
