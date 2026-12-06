"""The Factory release gate: the per-owner helper and ``GET /v1/info`` exposure."""

from __future__ import annotations

import contextvars

from omnigent.server.feature_flags import Feature, FeatureFlags

_current_user: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "factory_test_user", default=None
)


class _AllowlistFlags(FeatureFlags):
    """An embedded deployment's per-request read: Factory only for allowlisted callers."""

    def enabled(self, feature: Feature) -> bool:
        if feature is Feature.FACTORY:
            return _current_user.get() == "pilot@example.com"
        return super().enabled(feature)

    def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
        if feature is Feature.FACTORY:
            return user_id == "pilot@example.com"
        return feature in self.enabled_features
