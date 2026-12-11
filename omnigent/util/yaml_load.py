"""Parse YAML with libyaml when it's installed, with the pure-Python loaders' results.

PyYAML's pure-Python scanner and parser hold the GIL for the whole parse: tens
of milliseconds for a large agent spec, during which the server's event loop
can't run even when the parse is in a worker thread. libyaml does the same scan
and parse in C 12 to 30 times faster. :func:`load` hands the scanning and
parsing to libyaml and keeps the given loader's resolvers and constructors, so
values resolve exactly as that loader resolves them.
"""

from __future__ import annotations

import functools
from typing import IO

import yaml

# ``None`` when PyYAML was built without libyaml.
_LIBYAML_SAFE_LOADER: type[yaml.CSafeLoader] | None = getattr(yaml, "CSafeLoader", None)


@functools.cache
def _libyaml_twin(loader: type[yaml.SafeLoader]) -> type[yaml.CSafeLoader] | None:
    """Return a libyaml loader that resolves and constructs as *loader* does.

    :param loader: A ``yaml.SafeLoader`` subclass, e.g. one that narrows
        booleans to ``true``/``false``.
    :returns: The libyaml twin, or ``None`` when libyaml isn't available.
    """
    if _LIBYAML_SAFE_LOADER is None:
        return None
    return type(
        f"_LibYaml{loader.__name__}",
        (_LIBYAML_SAFE_LOADER,),
        {
            "yaml_implicit_resolvers": loader.yaml_implicit_resolvers,
            "yaml_path_resolvers": loader.yaml_path_resolvers,
            "yaml_constructors": loader.yaml_constructors,
            "yaml_multi_constructors": loader.yaml_multi_constructors,
        },
    )


def load(stream: str | IO[str], loader: type[yaml.SafeLoader] = yaml.SafeLoader) -> object:
    """Parse one YAML document, as ``yaml.load(stream, Loader=loader)`` does.

    A document libyaml rejects is parsed again by *loader* itself, so a
    malformed file raises the pure-Python parser's error, with its message
    and caret snippet.

    :param stream: The YAML text, or a seekable text file open at its start.
    :param loader: The ``yaml.SafeLoader`` subclass whose resolvers and
        constructors apply. Defaults to ``yaml.SafeLoader``, as in
        ``yaml.safe_load``.
    :returns: The parsed document.
    :raises yaml.YAMLError: When *loader* can't parse the document either.
    """
    twin = _libyaml_twin(loader)
    if twin is not None:
        start = 0 if isinstance(stream, str) else stream.tell()
        try:
            return yaml.load(stream, Loader=twin)
        except yaml.YAMLError:
            if not isinstance(stream, str):
                stream.seek(start)
    return yaml.load(stream, Loader=loader)


__all__ = ["load"]
