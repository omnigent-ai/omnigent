"""Parse YAML with libyaml's scanner when it's installed, with the pure-Python loaders' results.

PyYAML's pure-Python scanner and parser hold the GIL for the whole parse: tens
of milliseconds for a large agent spec, during which the server's event loop
can't run even when the parse is in a worker thread. :func:`load` has libyaml
scan and parse the text in C and keeps the rest in Python: PyYAML's own
composer builds the nodes, and the given loader's resolvers and constructors
build the values. Composing in Python also means a deeply nested document
raises ``RecursionError`` as before, instead of overflowing libyaml's native
stack.

libyaml accepts a few malformed constructs that PyYAML's scanner rejects, such
as a tab after a mapping colon. A document with a tab, or one libyaml rejects,
is parsed by the given loader itself, so it gets the pure-Python result or
error. The other differences are fuzz-grade constructs, such as ``>#``, that
libyaml accepts and the pure-Python parser rejects.
"""

from __future__ import annotations

import functools
from typing import IO, Any

import yaml
from yaml.composer import Composer
from yaml.constructor import SafeConstructor
from yaml.nodes import Node, ScalarNode
from yaml.resolver import Resolver

try:
    from yaml.cyaml import CParser as _LibYamlParser
except ImportError:  # PyYAML built without libyaml.
    _LibYamlParser = None


class _PyYamlComposer(Composer):
    """PyYAML's composer, reading libyaml's events as PyYAML's parser reports them."""

    # types-PyYAML annotates the anchor as a dict; it's the anchor's name, or None.
    def compose_scalar_node(self, anchor: dict[Any, Node]) -> ScalarNode:  # type: ignore[explicit-any]
        """Compose a scalar node, marking the non-specific ``!`` tag as PyYAML does.

        PyYAML's parser reports a scalar tagged ``!`` as plain-implicit, so it
        resolves like an untagged plain scalar (``a: !`` is ``None``). libyaml
        reports it as explicit, which would make it a string.

        :param anchor: The node's anchor, if any.
        :returns: The scalar node.
        """
        # pyrefly: ignore[missing-attribute]  # the libyaml parser supplies the events
        event = self.peek_event()
        if event.tag == "!":
            event.implicit = (True, False)
        return super().compose_scalar_node(anchor)


@functools.cache
def _libyaml_twin(loader: type[yaml.SafeLoader]) -> type | None:
    """Return a loader that scans with libyaml and composes and constructs as *loader* does.

    :param loader: A ``yaml.SafeLoader`` subclass, e.g. one that narrows
        booleans to ``true``/``false``.
    :returns: The twin, or ``None`` when libyaml isn't available.
    """
    if _LibYamlParser is None:
        return None
    parser = _LibYamlParser

    class _Twin(_PyYamlComposer, parser, SafeConstructor, Resolver):
        yaml_implicit_resolvers = loader.yaml_implicit_resolvers
        yaml_path_resolvers = loader.yaml_path_resolvers
        yaml_constructors = loader.yaml_constructors
        yaml_multi_constructors = loader.yaml_multi_constructors

        def __init__(self, stream: str | IO[str]) -> None:
            parser.__init__(self, stream)
            Composer.__init__(self)
            SafeConstructor.__init__(self)
            Resolver.__init__(self)

    _Twin.__name__ = _Twin.__qualname__ = f"_LibYaml{loader.__name__}"
    return _Twin


def load(stream: str | IO[str], loader: type[yaml.SafeLoader] = yaml.SafeLoader) -> object:
    """Parse one YAML document, as ``yaml.load(stream, Loader=loader)`` does.

    :param stream: The YAML text, or a seekable text file open at its start.
    :param loader: The ``yaml.SafeLoader`` subclass whose resolvers and
        constructors apply. Defaults to ``yaml.SafeLoader``, as in
        ``yaml.safe_load``.
    :returns: The parsed document.
    :raises yaml.YAMLError: When *loader* can't parse the document.
    """
    twin = _libyaml_twin(loader)
    if twin is not None:
        if isinstance(stream, str):
            text = stream
        else:
            start = stream.tell()
            text = stream.read()
            stream.seek(start)
        if "\t" not in text:
            try:
                return yaml.load(text, Loader=twin)
            except yaml.YAMLError:
                pass
    # Without libyaml, or for a document it rejects or may read differently.
    return yaml.load(stream, Loader=loader)


__all__ = ["load"]
