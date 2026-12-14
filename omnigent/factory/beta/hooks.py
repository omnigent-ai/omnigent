"""Register beta's session callbacks and role working-state guidance.

Working-state guidance is read only after the instructions provider checks the
Factory and project gates. Its reader is removed with the event callbacks below.

A feature adds its callback to :data:`TURN_END` or :data:`COST_DELTA`. The runtime
joins them to the server's session hooks at startup whenever the beta module is
mounted, if some feature listed one. Usage callbacks check the deployment-wide
background gate on each call. Each event also passes
the beta tier's scoped gate (:meth:`~omnigent.factory.runtime.FactoryRuntime.beta_open`
for its project: the owner's ``factory`` flag, which holds the kill switch, beta
storage's readiness and the project's opt-in) and is skipped while it's closed.
Callbacks run off the request path, and events can be dropped. Turn ends can repeat,
so turn-end callbacks must be idempotent: key what they write by the event, never
count it twice. Each cost delta arrives at most once, and the cost callback adds it
to an approximate daily total (see :mod:`omnigent.factory.beta.cost`). A store
refusal (a cap, a rate limit, an oversized value) is logged, counted in
:data:`REFUSED` and dropped; nothing here fails the session.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import Counter
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, TypeVar

from omnigent.factory.beta.cost import record
from omnigent.factory.beta.memory import working_state_guidance
from omnigent.factory.beta.slack_manager import (
    clear_manager_checkpoint,
    first_start_marker,
    manager_mutation_problem,
    pause_unbound_manager,
)
from omnigent.factory.beta.store import BetaStoreError
from omnigent.factory.beta.usage import record_turn_end

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime, SessionCostDelta, SessionTurnEnd

_logger = logging.getLogger(__name__)

_EventT = TypeVar("_EventT", "SessionCostDelta", "SessionTurnEnd")

#: Callbacks for a turn's end in a Factory session, called with the runtime.
TURN_END: list[Callable[[FactoryRuntime, SessionTurnEnd], None]] = [record_turn_end]
#: Callbacks for a priced turn in a Factory session, called with the runtime.
COST_DELTA: list[Callable[[FactoryRuntime, SessionCostDelta], None]] = [record]

#: Store refusals the callbacks dropped, by refusal (``BetaCapError``, ...).
REFUSED: Counter[str] = Counter()
_lock = threading.Lock()


def count_refused(refusal: str, count: int = 1) -> None:
    """Add *count* dropped store refusals of the kind *refusal* to :data:`REFUSED`."""
    with _lock:
        REFUSED[refusal] += count


def _always() -> bool:
    return True


def register(runtime: FactoryRuntime) -> Callable[[], None]:
    """Join the listed callbacks to *runtime*'s session hooks; returns a function that stops them.

    Registers nothing for an event no feature listed a callback for. Turn-end
    capture skips reads when no listed callback is eligible. Usage checks its
    background gate on each call; each event also passes its scoped gate.
    """
    previous_loop = runtime.slack_manager_loop
    try:
        runtime.slack_manager_loop = asyncio.get_running_loop()
    except RuntimeError:
        runtime.slack_manager_loop = None
    previous_mutation = runtime.slack_manager_mutation_problem
    mutation = partial(manager_mutation_problem, runtime)
    runtime.slack_manager_mutation_problem = mutation
    previous_preflight = runtime.slack_manager_preflight
    preflight = partial(pause_unbound_manager, runtime)
    runtime.slack_manager_preflight = preflight
    previous_first_start = runtime.slack_manager_first_start
    first_start = partial(first_start_marker, runtime)
    runtime.slack_manager_first_start = first_start
    previous_clear = runtime.slack_manager_clear_checkpoint
    clear_checkpoint = partial(clear_manager_checkpoint, runtime)
    runtime.slack_manager_clear_checkpoint = clear_checkpoint
    stops = [runtime.register_working_state_guidance(partial(working_state_guidance, runtime))]
    turn_callbacks = list(TURN_END)
    if turn_callbacks:
        stops.append(
            runtime.on_turn_end(
                _dispatcher(runtime, turn_callbacks),
                enabled=_always,
                eligible=lambda: any(
                    callback is not record_turn_end or runtime.background_enabled()
                    for callback in turn_callbacks
                ),
            )
        )
    if COST_DELTA:
        stops.append(runtime.on_cost_delta(_dispatcher(runtime, COST_DELTA), enabled=_always))

    def stop() -> None:
        runtime.slack_manager_loop = previous_loop
        if runtime.slack_manager_mutation_problem is mutation:
            runtime.slack_manager_mutation_problem = previous_mutation
        if runtime.slack_manager_preflight is preflight:
            runtime.slack_manager_preflight = previous_preflight
        if runtime.slack_manager_first_start is first_start:
            runtime.slack_manager_first_start = previous_first_start
        if runtime.slack_manager_clear_checkpoint is clear_checkpoint:
            runtime.slack_manager_clear_checkpoint = previous_clear
        for each in stops:
            each()

    return stop


def _dispatcher(
    runtime: FactoryRuntime, callbacks: list[Callable[[FactoryRuntime, _EventT], None]]
) -> Callable[[_EventT], None]:
    def dispatch(event: _EventT) -> None:
        # The runtime has just read the session's project, so this gate's read is cached.
        project_id = event.conversation.project_id
        if project_id is None or not runtime.beta_open(project_id):
            return
        for callback in tuple(callbacks):
            try:
                callback(runtime, event)
            except BetaStoreError as exc:
                count_refused(type(exc).__name__)
                _logger.warning(
                    "A beta session hook's write was refused and dropped (%s): %s",
                    type(exc).__name__,
                    exc,
                )
            except Exception:
                _logger.exception("A beta session hook failed")

    return dispatch
