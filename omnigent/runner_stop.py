"""Private acknowledgement fences for one intentionally stopped runner."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from uuid import UUID

from omnigent.session_recovery import RECOVERY_LABEL_PREFIX

# Older public label APIs already hide and reject this namespace.
RUNNER_STOP_FENCE_LABEL_KEY = RECOVERY_LABEL_PREFIX + "runner_stop_fence_v1"


def normalize_runner_stop_epoch(value: object) -> str | None:
    """Return a UUID4 activation epoch; an empty or invalid value disables fencing."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        epoch = UUID(value.strip())
    except ValueError:
        return None
    return str(epoch) if epoch.version == 4 else None


@dataclass(frozen=True)
class RunnerStopFence:
    """One pending or acknowledged Stop generation, independently of recovery."""

    epoch: str
    runner_id: str
    stop_id: str
    confirmed: bool = False
    schema: int = 1

    def __post_init__(self) -> None:
        epoch = normalize_runner_stop_epoch(self.epoch)
        if epoch is None:
            raise ValueError("Runner Stop fencing requires a UUID4 activation epoch")
        if not isinstance(self.runner_id, str) or not self.runner_id or len(self.runner_id) > 256:
            raise ValueError("Runner Stop fencing requires a bounded runner identity")
        if not isinstance(self.stop_id, str):
            raise ValueError("Runner Stop fencing requires a UUID4 Stop identity")
        try:
            stop = UUID(self.stop_id)
        except ValueError as exc:
            raise ValueError("Runner Stop fencing requires a UUID4 Stop identity") from exc
        if stop.version != 4:
            raise ValueError("Runner Stop fencing requires a UUID4 Stop identity")
        if type(self.confirmed) is not bool or type(self.schema) is not int or self.schema != 1:
            raise ValueError("Unsupported Runner Stop fence state")
        object.__setattr__(self, "epoch", epoch)
        object.__setattr__(self, "stop_id", stop.hex)

    def to_json(self) -> str:
        """Encode only the bounded private fence fields."""
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)

    @classmethod
    def from_json(cls, value: str | None) -> RunnerStopFence | None:
        """Leave malformed or future records uninterpreted, never confirmed."""
        if not value:
            return None
        try:
            data = json.loads(value)
            if not isinstance(data, dict) or set(data) != {
                "epoch",
                "runner_id",
                "stop_id",
                "confirmed",
                "schema",
            }:
                return None
            return cls(**data)
        except (TypeError, ValueError):
            return None
