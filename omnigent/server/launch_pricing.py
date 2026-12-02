"""Publish immutable launch identities through the existing artifact and conversation stores."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Mapping
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from omnigent.db.db_models import workspace_scope
from omnigent.launch_pricing import LaunchPricingIdentity
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.conversation_store.launch_pricing import (
    READY,
    RETIRING,
    ConversationLaunchPricingStore,
    LaunchContextRecord,
    StaleLaunchReport,
)
from omnigent.stores.conversation_store.launch_usage import (
    LaunchUsage,
    LaunchUsageResult,
    initial_checkpoint,
)

_logger = logging.getLogger(__name__)


class LaunchReport(BaseModel):
    """Optional runner report; the server supplies ownership and the artifact key."""

    model_config = ConfigDict(extra="forbid")

    admission_id: UUID
    invocation_id: UUID
    sequence: Annotated[int, Field(strict=True, gt=0, lt=2**63)]
    identity: LaunchPricingIdentity
    baseline: dict[str, int | float] = Field(default_factory=dict)
    historical: bool = Field(default=False, strict=True)


class LaunchWritePending(RuntimeError):
    """A prior writer owns this key and must never be overwritten by a retry."""


def _identity_payload(
    identity: LaunchPricingIdentity, baseline: Mapping[str, int | float]
) -> bytes:
    return json.dumps(
        {"identity": identity.model_dump(mode="json"), "baseline": dict(baseline)},
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


class LaunchPricingService:
    """Keep external writes reachable before I/O and publish their reference afterward."""

    def __init__(self, store: ConversationLaunchPricingStore, artifacts: ArtifactStore) -> None:
        self.store = store
        self.artifacts = artifacts

    def publish(self, session_id: str, runner_id: str, report: LaunchReport) -> str:
        """Acknowledge the same identity after a retry without reactivating an old launch."""
        initial_checkpoint(report.baseline)
        identity_payload = _identity_payload(report.identity, report.baseline)
        record, owns_write = self.store.prepare(
            session_id,
            runner_id=runner_id,
            admission_id=report.admission_id.hex,
            invocation_id=report.invocation_id.hex,
            sequence=report.sequence,
            identity_digest=hashlib.sha256(identity_payload).digest(),
            baseline=report.baseline,
            historical=report.historical,
        )
        if owns_write:
            artifact = {
                "version": 1,
                "workspace_id": record.workspace_id,
                "session_id": record.conversation_id,
                "context_id": record.id,
                "invocation_id": record.invocation_id,
                "identity": report.identity.model_dump(mode="json"),
                "baseline": report.baseline,
            }
            # A failed or interrupted put leaves its durable owner and cleanup intent.
            self.artifacts.put(
                record.artifact_key,
                json.dumps(artifact, allow_nan=False, sort_keys=True).encode("utf-8"),
            )
            record = self.store.finish_write(session_id, record.id, write_finished=True)
        elif record.state != READY:
            try:
                self.read_identity(record)
            except KeyError as exc:
                raise LaunchWritePending("launch identity publication is still pending") from exc
            # The first put may still finish later; recovery must retain cleanup intent.
            record = self.store.finish_write(session_id, record.id, write_finished=False)
        if record.state == RETIRING:
            raise StaleLaunchReport("session was deleted during launch publication")
        return record.id

    def read_identity(self, record: LaunchContextRecord) -> LaunchPricingIdentity:
        """Validate every ownership field before using an artifact to price usage."""
        artifact = json.loads(self.artifacts.get(record.artifact_key))
        expected = {
            "version": 1,
            "workspace_id": record.workspace_id,
            "session_id": record.conversation_id,
            "context_id": record.id,
            "invocation_id": record.invocation_id,
        }
        if not isinstance(artifact, dict) or any(
            type(artifact.get(key)) is not type(value) or artifact[key] != value
            for key, value in expected.items()
        ):
            raise ValueError("launch artifact ownership mismatch")
        identity = LaunchPricingIdentity.model_validate(artifact.get("identity"))
        baseline = artifact.get("baseline")
        if not isinstance(baseline, dict):
            raise ValueError("invalid launch artifact baseline")
        initial_checkpoint(baseline)
        digest = hashlib.sha256(_identity_payload(identity, baseline)).digest()
        if digest != record.identity_digest:
            raise ValueError("launch artifact identity mismatch")
        return identity

    def account_usage(
        self, session_id: str, context_id: str, report: LaunchUsage
    ) -> LaunchUsageResult | None:
        """A failed identity/catalog read must still preserve counts and reported USD."""
        record = self.store.get(session_id, context_id)
        if record is None or record.state != READY:
            return None
        pricing = None
        try:
            identity = self.read_identity(record)
            pricing = identity.resolve_pricing(report.model)
        except Exception:
            _logger.warning(
                "Launch pricing estimate unavailable; "
                "recording reported usage without an estimate",
                extra={"session_id": session_id, "launch_context_id": context_id},
                exc_info=True,
            )
        return self.store.account_usage(session_id, context_id, report, pricing)

    def cleanup_page(self) -> int:
        """Delete one indexed batch, retaining intent until the original write is finished."""
        records = self.store.cleanup_page_across_workspaces()
        for record in records:
            with workspace_scope(record.workspace_id):
                claimed = self.store.claim_cleanup(record.conversation_id, record.id)
                if claimed is not None:
                    try:
                        self.artifacts.delete(claimed.artifact_key)
                    except Exception:
                        self.store.defer_cleanup(claimed.conversation_id, claimed.id)
                        _logger.warning(
                            "Launch pricing artifact deletion deferred",
                            extra={"launch_context_id": claimed.id},
                            exc_info=True,
                        )
                        continue
                    self.store.finish_cleanup(claimed.conversation_id, claimed.id)
        return len(records)


async def run_launch_pricing_cleanup(service: LaunchPricingService) -> None:
    """Resume durable cleanup after restart, including when new reporting is disabled."""
    while True:
        delay = 60
        try:
            if await asyncio.to_thread(service.cleanup_page) == 100:
                delay = 1
        except Exception:
            _logger.warning("Launch pricing artifact cleanup deferred", exc_info=True)
        await asyncio.sleep(delay)
