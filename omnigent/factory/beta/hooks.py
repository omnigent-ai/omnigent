"""The beta features' reactions to Factory sessions' turn ends and cost deltas.

A feature adds its callback to :data:`TURN_END` or :data:`COST_DELTA`. The runtime
joins them to the server's session hooks at startup, only while the server's
background gate (the one beta retention asks) is open and only if some feature
listed one. Callbacks run off the request path, only for Factory sessions. Turn
ends can repeat and events can be dropped, so callbacks must be idempotent: key
what they write by the event, never count it twice. A store refusal (a cap, a rate
limit, an oversized value) is logged, counted in :data:`REFUSED` and dropped;
nothing here fails the session.
"""

from __future__ import annotations

import logging
import threading
from collections import Counter
from collections.abc import Callable
from typing import TYPE_CHECKING, TypeVar

from omnigent.factory.beta.store import BetaStoreError

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime, SessionCostDelta, SessionTurnEnd

_logger = logging.getLogger(__name__)

_EventT = TypeVar("_EventT")

#: Callbacks for a turn's end in a Factory session, called with the runtime.
TURN_END: list[Callable[[FactoryRuntime, SessionTurnEnd], None]] = []
#: Callbacks for a priced turn in a Factory session, called with the runtime.
COST_DELTA: list[Callable[[FactoryRuntime, SessionCostDelta], None]] = []

#: Store refusals the callbacks dropped, by refusal (``BetaCapError``, ...).
REFUSED: Counter[str] = Counter()
_lock = threading.Lock()


def register(runtime: FactoryRuntime, *, enabled: Callable[[], bool]) -> Callable[[], None]:
    """Join the listed callbacks to *runtime*'s session hooks; returns a function that stops them.

    Registers nothing unless *enabled*, the server's background gate, is open, nor for
    an event no feature listed a callback for.
    """
    stops: list[Callable[[], None]] = []
    if TURN_END:
        stops.append(runtime.on_turn_end(_dispatcher(runtime, TURN_END), enabled=enabled))
    if COST_DELTA:
        stops.append(runtime.on_cost_delta(_dispatcher(runtime, COST_DELTA), enabled=enabled))

    def stop() -> None:
        for each in stops:
            each()

    return stop


def _dispatcher(
    runtime: FactoryRuntime, callbacks: list[Callable[[FactoryRuntime, _EventT], None]]
) -> Callable[[_EventT], None]:
    def dispatch(event: _EventT) -> None:
        for callback in tuple(callbacks):
            try:
                callback(runtime, event)
            except BetaStoreError as exc:
                with _lock:
                    REFUSED[type(exc).__name__] += 1
                _logger.warning(
                    "A beta session hook's write was refused and dropped (%s): %s",
                    type(exc).__name__,
                    exc,
                )
            except Exception:
                _logger.exception("A beta session hook failed")

    return dispatch
