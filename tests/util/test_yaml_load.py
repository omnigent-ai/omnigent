"""Tests for :mod:`omnigent.util.yaml_load`: libyaml parsing with the pure-Python results."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from omnigent.inner.loader import _OmnigentYamlLoader
from omnigent.spec.parser import _FRONTMATTER_RE, _ConfigYamlLoader
from omnigent.util import yaml_load

_REPO = Path(__file__).resolve().parents[2]
_LOADERS = [yaml.SafeLoader, _ConfigYamlLoader, _OmnigentYamlLoader]
_LOADER_IDS = ["SafeLoader", "_ConfigYamlLoader", "_OmnigentYamlLoader"]

requires_libyaml = pytest.mark.skipif(
    yaml_load._LibYamlParser is None, reason="PyYAML was built without libyaml"
)


def _example_documents() -> list[tuple[str, str]]:
    """Every YAML document under ``examples/``: whole YAML files and SKILL.md frontmatter."""
    documents = []
    for path in sorted((_REPO / "examples").rglob("*")):
        relative = str(path.relative_to(_REPO))
        if path.suffix in {".yaml", ".yml"}:
            documents.append((relative, path.read_text(encoding="utf-8")))
        elif path.name == "SKILL.md":
            match = _FRONTMATTER_RE.match(path.read_text(encoding="utf-8"))
            if match:
                documents.append((f"{relative} frontmatter", match.group(1)))
    assert len(documents) >= 30, "expected the examples' YAML documents"
    return documents


_EXAMPLES = _example_documents()


@requires_libyaml
@pytest.mark.parametrize("loader", _LOADERS, ids=_LOADER_IDS)
@pytest.mark.parametrize(("name", "text"), _EXAMPLES, ids=[name for name, _ in _EXAMPLES])
def test_examples_parse_the_same_as_the_pure_python_loader(
    name: str, text: str, loader: type[yaml.SafeLoader]
) -> None:
    del name
    # repr compares key order and value types (1 vs 1.0 vs True), not just equality.
    assert repr(yaml_load.load(text, loader)) == repr(yaml.load(text, Loader=loader))


@requires_libyaml
@pytest.mark.parametrize("loader", [_ConfigYamlLoader, _OmnigentYamlLoader])
def test_spec_loaders_keep_their_narrowed_booleans(loader: type[yaml.SafeLoader]) -> None:
    twin = yaml_load._libyaml_twin(loader)
    libyaml_parser = yaml_load._LibYamlParser
    assert twin is not None and libyaml_parser is not None
    assert issubclass(twin, libyaml_parser)
    text = "on: [tool_call]\noff: yes\nenabled: true\nstrict: False\nmode: no\n"
    assert yaml_load.load(text, loader) == {
        "on": ["tool_call"],
        "off": "yes",
        "enabled": True,
        "strict": False,
        "mode": "no",
    }
    # The default loader still follows YAML 1.1, as yaml.safe_load does.
    assert yaml_load.load(text) == {
        True: ["tool_call"],
        False: True,
        "enabled": True,
        "strict": False,
        "mode": False,
    }


@requires_libyaml
@pytest.mark.parametrize("loader", _LOADERS, ids=_LOADER_IDS)
def test_parse_errors_keep_the_pure_python_message(loader: type[yaml.SafeLoader]) -> None:
    text = "name: demo\nprompt: |\n  ok\n tools: [a\n"
    with pytest.raises(yaml.YAMLError) as pure:
        yaml.load(text, Loader=loader)
    with pytest.raises(yaml.YAMLError) as fast:
        yaml_load.load(text, loader)
    assert type(fast.value) is type(pure.value)
    assert str(fast.value) == str(pure.value)
    assert "^" in str(fast.value), "the caret snippet survives"


@requires_libyaml
def test_a_file_that_fails_to_parse_is_reread_from_its_start(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("name: demo\nprompt: [unclosed\n", encoding="utf-8")
    with open(path) as f, pytest.raises(yaml.YAMLError) as pure:
        yaml.load(f, Loader=_OmnigentYamlLoader)
    with open(path) as f, pytest.raises(yaml.YAMLError) as fast:
        yaml_load.load(f, _OmnigentYamlLoader)
    assert str(fast.value) == str(pure.value)
    assert str(path) in str(fast.value)


# Edge-case documents: each must give the pure-Python loader's value, or its
# exact error. Tabs and libyaml rejections take the pure-Python loader itself.
_EDGE_DOCUMENTS = [
    "a: !\n",
    "a: ! ''\n",
    "a: !\nb: [1, !]\n",
    "a:\t1\n",
    "a:\n\tb: 1\n",
    "key: value\twith tab\n",
    "a: [1, 2\n",
    "a: {b: 1\n",
    "a: 1\n b: 2\n",
    "- a\nb: 1\n",
    "a: *missing\n",
    "a: &x 1\nb: *x\n",
    "? complex\n: key\n",
    "a: 'unterminated\n",
    "%YAML 1.1\n---\na: 1\n",
    "",
    "# only a comment\n",
]


def _outcome(load: object) -> str:
    """The ``repr`` of a parse result, or its exception's type and message."""
    try:
        return repr(load())  # type: ignore[operator]
    except yaml.YAMLError as exc:
        return f"{type(exc).__name__}: {exc}"


@requires_libyaml
@pytest.mark.parametrize("loader", _LOADERS, ids=_LOADER_IDS)
@pytest.mark.parametrize("text", _EDGE_DOCUMENTS)
def test_edge_documents_match_the_pure_python_value_or_error(
    text: str, loader: type[yaml.SafeLoader]
) -> None:
    assert _outcome(lambda: yaml_load.load(text, loader)) == _outcome(
        lambda: yaml.load(text, Loader=loader)
    )


# Malformed constructs libyaml accepts and PyYAML's scanner rejects. Since
# PyYAML rejects them, they can't change the value of a document it accepts.
_LIBYAML_ONLY_DOCUMENTS = [">#\n", "{-ab?}\n"]


@requires_libyaml
@pytest.mark.parametrize("loader", _LOADERS, ids=_LOADER_IDS)
def test_every_document_pyyaml_accepts_parses_to_the_same_value(
    loader: type[yaml.SafeLoader],
) -> None:
    corpus = [*_EDGE_DOCUMENTS, *_LIBYAML_ONLY_DOCUMENTS, *(text for _, text in _EXAMPLES)]
    accepted = 0
    for text in corpus:
        try:
            expected = repr(yaml.load(text, Loader=loader))
        except yaml.YAMLError:
            continue
        accepted += 1
        assert repr(yaml_load.load(text, loader)) == expected, text
    assert accepted >= len(_EXAMPLES)
    for text in _LIBYAML_ONLY_DOCUMENTS:
        with pytest.raises(yaml.YAMLError):
            yaml.load(text, Loader=loader)


@requires_libyaml
def test_a_deeply_nested_document_is_rejected_without_crashing() -> None:
    # Composing natively, libyaml overflowed its stack on this and killed the process.
    script = """
import threading
from omnigent.spec.parser import _ConfigYamlLoader
from omnigent.util import yaml_load

outcome = []

def parse():
    try:
        yaml_load.load("[" * 60_000 + "]" * 60_000, _ConfigYamlLoader)
        outcome.append("parsed")
    except RecursionError:
        outcome.append("rejected")

worker = threading.Thread(target=parse)
worker.start()
worker.join()
print(outcome[0])
"""
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=120, check=False
    )
    assert (done.returncode, done.stdout.strip()) == (0, "rejected"), done.stderr[-2000:]


def test_without_libyaml_the_pure_python_loader_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(yaml_load, "_LibYamlParser", None)
    yaml_load._libyaml_twin.cache_clear()
    try:
        assert yaml_load._libyaml_twin(_ConfigYamlLoader) is None
        assert yaml_load.load("on: [tool_call]\n", _ConfigYamlLoader) == {"on": ["tool_call"]}
    finally:
        yaml_load._libyaml_twin.cache_clear()
