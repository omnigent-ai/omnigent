"""The design tools' page operations in the Chrome browser stream's shown tab.

The stream's viewer shows frames, so Annotate asks the runner what is on the page.
A request names a fixed operation with checked values, never a script: the runner
builds the script with page-script builders it ships (the desktop app's
``designToolsPage.mjs``, packaged unchanged, and this tab's ``chromeDesignTools.mjs``)
and runs it in an isolated world of the tab, out of the page's reach.

- ``hit_test`` names the element at a point, as the desktop's hit test does, but out of
  the markup of words or an icon to the element holding it. Its key is the world's, so
  the runner prefixes it with the document's number: a key from an earlier document
  never names an element of a later one.
- ``react`` names the components round a keyed element. The isolated world can't read
  the page's own JavaScript, where React keeps them, so the first time a document is
  asked, the runner adds a small listener to the page's own world
  (``COMPONENT_PROBE_JS``) that answers with names only. Pages never asked get nothing.

Every answer is the page's own data, so the viewer treats it as untrusted.
"""

from __future__ import annotations

import asyncio
import functools
import json
import re
from collections.abc import Mapping
from importlib.resources import files
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    # chrome_browser imports this module, so its types are only named here.
    from omnigent.runner.chrome_browser import CdpConnection

# The operations a runner answers, named in ``ready`` so a viewer offers only those.
DESIGN_OPS: Final[tuple[str, ...]] = ("hit_test", "react")
# Longer than a page script takes, unless the page is stuck (paused in DevTools, or busy).
DESIGN_DEADLINE_S: Final[float] = 2.0

_DESIGN_WORLD: Final[str] = "omnigent-design-tools"
_DESIGN_GLOBAL: Final[str] = "__omnigentDesignScripts"
# The builder modules, in the order the loader joins them; neither imports anything.
_DESIGN_MODULES: Final[tuple[str, ...]] = ("designToolsPage.mjs", "chromeDesignTools.mjs")
# A hit is a few hundred characters (each field is cut to 200 in the page).
MAX_DESIGN_ANSWER_CHARS: Final[int] = 16 * 1024
# A viewer's key: the document's number, then the world's own key for the element.
_VIEWER_KEY: Final[re.Pattern[str]] = re.compile(r"(\d{1,9})-(e\d{1,15})")
_WORLD_KEY: Final[re.Pattern[str]] = re.compile(r"e\d{1,15}")
# What Chrome says when the world's document is gone (it navigated).
_GONE_CONTEXT: Final[re.Pattern[str]] = re.compile(
    r"Cannot find context|context was destroyed|Inspected target navigated", re.IGNORECASE
)
_NULL: Final[str] = "null"


class DesignOpError(Exception):
    """An operation the runner couldn't do; its message is for the viewer."""


@functools.cache
def design_script_builders_js() -> str:
    """The design-tool page builders as one script for an isolated world."""
    bodies = []
    for name in _DESIGN_MODULES:
        source = files("omnigent.resources.chrome_browser").joinpath(name).read_text()
        if any(line.startswith("import ") for line in source.splitlines()):
            raise RuntimeError(f"{name} gained imports; update the design tools loader")
        bodies.append(re.sub(r"^export (?=function |const )", "", source, flags=re.MULTILINE))
    joined = "\n".join(bodies)
    return (
        "(() => {\n"
        '"use strict";\n'
        f"{joined}\n"
        f"globalThis.{_DESIGN_GLOBAL} = {{ hitTest: meaningfulHitTestScript, "
        "components: componentsScript, componentProbe: COMPONENT_PROBE_JS };\n"
        "})()"
    )


class DesignWorld:
    """The isolated world the design tools work in, in one viewer's shown tab."""

    def __init__(self, cdp: CdpConnection) -> None:
        self._cdp = cdp
        # The world in the tab's current document: its DevTools session, context and number.
        self._context: tuple[str, int, int] | None = None
        self._documents = 0
        # The document whose own world has the component listener.
        self._probed: int | None = None
        # Requests run side by side; only the first of them makes the world.
        self._making = asyncio.Lock()

    def forget(self) -> None:
        """The shown document changed: its world, and the keys in it, went with it."""
        self._context = None

    async def hit_test(self, session_id: str, frame_id: str, x: float, y: float) -> str:
        """The element meant at a viewport point: JSON ``{ element, rect, key }``, or null."""
        for attempt in range(2):
            context_id, document = await self._world(session_id, frame_id)
            try:
                answer = await self._built(
                    session_id, context_id, f"{_DESIGN_GLOBAL}.hitTest({x!r}, {y!r})"
                )
            except DesignOpError:
                raise
            except Exception as exc:
                # The world's document went before the runner heard: once more, in a new one.
                if attempt == 1 or not _GONE_CONTEXT.search(str(exc)):
                    raise
                self.forget()
                continue
            return _with_document(answer, document)
        raise AssertionError("unreachable")

    async def components(self, session_id: str, key: str) -> str:
        """The components round element *key*: JSON ``{ components }``, or JSON null."""
        found = _VIEWER_KEY.fullmatch(key)
        context = self._context
        # Only the document that gave the key has its element.
        if found is None or context is None or context[0] != session_id:
            return _NULL
        _session, context_id, document = context
        if int(found.group(1)) != document:
            return _NULL
        try:
            await self._probe(session_id, context_id, document)
            return await self._built(
                session_id,
                context_id,
                f"{_DESIGN_GLOBAL}.components({json.dumps(found.group(2))})",
            )
        except DesignOpError:
            raise
        except Exception as exc:
            if _GONE_CONTEXT.search(str(exc)):
                self.forget()
                return _NULL
            raise

    async def _probe(self, session_id: str, context_id: int, document: int) -> None:
        """Give the document's own world the component listener, once."""
        async with self._making:
            if self._probed == document:
                return
            probe = await self._evaluate(
                session_id, context_id, f"{_DESIGN_GLOBAL}.componentProbe"
            )
            if not isinstance(probe, str):
                raise DesignOpError("The page couldn't answer.")
            # The page's own world: no context, so Chrome runs it in the main one.
            await self._evaluate(session_id, None, probe)
            self._probed = document

    async def _built(self, session_id: str, context_id: int, build: str) -> str:
        """Build a script in the world, run it there, and give its JSON answer."""
        script = await self._evaluate(session_id, context_id, build)
        if not isinstance(script, str):
            raise DesignOpError("The page couldn't answer.")
        return _answer(await self._evaluate(session_id, context_id, script))

    async def _world(self, session_id: str, frame_id: str) -> tuple[int, int]:
        async with self._making:
            if self._context is not None and self._context[0] == session_id:
                return self._context[1], self._context[2]
            world = await self._cdp.command(
                "Page.createIsolatedWorld",
                {"frameId": frame_id, "worldName": _DESIGN_WORLD},
                session_id=session_id,
            )
            context_id = int(world["executionContextId"])
            await self._evaluate(session_id, context_id, design_script_builders_js())
            self._documents += 1
            self._context = (session_id, context_id, self._documents)
            return context_id, self._documents

    async def _evaluate(self, session_id: str, context_id: int | None, expression: str) -> object:
        # Chrome stops the script at the deadline too, rather than leaving it running unheard.
        params: dict[str, Any] = {
            "expression": expression,
            "returnByValue": True,
            "timeout": int(DESIGN_DEADLINE_S * 1000),
        }
        if context_id is not None:
            params["contextId"] = context_id
        result = await self._cdp.command("Runtime.evaluate", params, session_id=session_id)
        if isinstance(result.get("exceptionDetails"), Mapping):
            raise DesignOpError("The page couldn't answer.")
        return result.get("result", {}).get("value")


def _answer(value: object) -> str:
    """A page script's JSON answer, as the viewer gets it."""
    if not isinstance(value, str) or len(value) > MAX_DESIGN_ANSWER_CHARS:
        raise DesignOpError("The page's answer wasn't usable.")
    return value


def _with_document(answer: str, document: int) -> str:
    """A hit's answer with its key the viewer's: prefixed with the document's number."""
    try:
        hit = json.loads(answer)
    except ValueError as exc:
        raise DesignOpError("The page's answer wasn't usable.") from exc
    if hit is None:
        return _NULL
    if not isinstance(hit, dict):
        raise DesignOpError("The page's answer wasn't usable.")
    key = hit.get("key")
    if isinstance(key, str) and _WORLD_KEY.fullmatch(key):
        hit["key"] = f"{document}-{key}"
    else:
        hit.pop("key", None)
    return json.dumps(hit, separators=(",", ":"))


def design_request_point(payload: Mapping[str, Any], limit: float) -> tuple[float, float] | None:
    """A ``hit_test``'s point, checked: finite and inside ``±limit`` CSS pixels."""
    point = []
    for name in ("x", "y"):
        value = payload.get(name)
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        number = float(value)
        if not (-limit <= number <= limit):
            return None
        point.append(number)
    return point[0], point[1]


def design_result(request_id: str, *, result: str | None = None, error: str | None = None) -> str:
    """A ``design_result`` message: the operation's answer, or why there is none."""
    message: dict[str, Any] = {"type": "design_result", "id": request_id}
    if error is not None:
        message["error"] = error
    else:
        message["result"] = result
    return json.dumps(message, separators=(",", ":"))
