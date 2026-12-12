"""Retarget the user's subagent model settings onto a managed Pi provider set.

A managed Pi agent dir replaces the user's ``models.json`` with Omnigent's
providers, so ``subagents`` settings copied from the user's ``settings.json``
can name providers that no longer exist (e.g. ``my-gateway/model-a``). When a
user provider and a managed provider target the same host, they serve the same
model namespace, so model pins and ``modelScope`` patterns are extended to the
managed provider ids. Unrelated providers and the original entries are kept.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias, cast
from urllib.parse import urlsplit

_logger = logging.getLogger(__name__)

_Settings: TypeAlias = dict[str, object]

# Pi thinking levels accepted as a ``provider/model:level`` suffix.
_THINKING_SUFFIXES = frozenset({"off", "minimal", "low", "medium", "high", "xhigh"})
# Reserved ``modelScope`` entries that never name a provider.
_RESERVED_SCOPE_ENTRIES = frozenset({"inherit", "scoped"})


@dataclass(frozen=True)
class _ManagedProvider:
    """A provider from the managed ``models.json``.

    :param base_url: Normalised base URL, e.g. ``"https://host/ai-gateway/codex/v1"``.
    :param host: Lower-cased URL host, e.g. ``"host"``.
    :param model_ids: Model ids the provider serves, in listing order.
    """

    base_url: str
    host: str
    model_ids: tuple[str, ...]


def _read_providers(path: Path) -> dict[str, dict[str, object]]:
    """Return the ``providers`` mapping of a Pi ``models.json``, or ``{}``."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        _logger.warning("Ignoring unreadable Pi models config at %s: %s", path, exc)
        return {}
    providers = raw.get("providers") if isinstance(raw, dict) else None
    if not isinstance(providers, dict):
        return {}
    return {
        provider_id: cast(dict[str, object], payload)
        for provider_id, payload in providers.items()
        if isinstance(provider_id, str) and isinstance(payload, dict)
    }


def _normalise_base_url(value: object) -> tuple[str, str] | None:
    """Return ``(base_url, host)`` for a provider ``baseUrl``, or ``None``."""
    if not isinstance(value, str) or not value.strip():
        return None
    base_url = value.strip().rstrip("/")
    host = urlsplit(base_url).netloc.lower()
    return (base_url, host) if host else None


def _glob_matches(pattern: str, value: str) -> bool:
    """Match ``modelScope`` globs: only ``*`` is special, case-insensitive."""
    regex = ".*".join(re.escape(part) for part in pattern.split("*"))
    return re.fullmatch(regex, value, flags=re.IGNORECASE) is not None


class _ProviderRetargeter:
    """Maps user provider references onto same-host managed providers."""

    def __init__(
        self,
        user_providers: Mapping[str, dict[str, object]],
        managed_providers: Mapping[str, dict[str, object]],
    ) -> None:
        self._managed: dict[str, _ManagedProvider] = {}
        for provider_id, payload in managed_providers.items():
            location = _normalise_base_url(payload.get("baseUrl"))
            if location is None:
                continue
            models = payload.get("models")
            model_ids = tuple(
                model["id"]
                for model in (models if isinstance(models, list) else [])
                if isinstance(model, dict) and isinstance(model.get("id"), str)
            )
            self._managed[provider_id] = _ManagedProvider(location[0], location[1], model_ids)
        # User provider id -> (base_url, host), for ids the managed set doesn't define.
        self._user: dict[str, tuple[str, str]] = {}
        for provider_id, payload in user_providers.items():
            location = _normalise_base_url(payload.get("baseUrl"))
            if location is not None and provider_id not in managed_providers:
                if any(managed.host == location[1] for managed in self._managed.values()):
                    self._user[provider_id] = location

    @property
    def active(self) -> bool:
        """Whether any user provider has a same-host managed counterpart."""
        return bool(self._user)

    def _candidates(self, user_provider_id: str) -> list[str]:
        """Same-host managed providers, those with the same base URL first."""
        base_url, host = self._user[user_provider_id]
        same_host = [pid for pid, managed in self._managed.items() if managed.host == host]
        return sorted(same_host, key=lambda pid: self._managed[pid].base_url != base_url)

    def same_surface(self, user_provider_id: str) -> str | None:
        """Return the managed provider with the same base URL as a user provider."""
        if user_provider_id not in self._user:
            return None
        base_url = self._user[user_provider_id][0]
        return next(
            (pid for pid, managed in self._managed.items() if managed.base_url == base_url),
            None,
        )

    def model_ref(self, reference: str) -> str:
        """Retarget ``provider/model[:level]`` to the managed provider serving it."""
        provider_id, separator, model = reference.partition("/")
        if not separator or provider_id not in self._user or not model:
            return reference
        model_id, colon, level = model.rpartition(":")
        suffix = f":{level}" if colon and level in _THINKING_SUFFIXES else ""
        if not suffix:
            model_id = model
        for candidate in self._candidates(provider_id):
            if model_id in self._managed[candidate].model_ids:
                return f"{candidate}/{model_id}{suffix}"
        return reference

    def scope_patterns(self, pattern: str) -> list[str]:
        """Return *pattern* plus equivalent patterns for same-host managed providers."""
        provider_glob, separator, model_glob = pattern.partition("/")
        if pattern in _RESERVED_SCOPE_ENTRIES or not separator or not model_glob:
            return [pattern]
        expanded = [pattern]
        for user_provider_id in self._user:
            if not _glob_matches(provider_glob, user_provider_id):
                continue
            for candidate in self._candidates(user_provider_id):
                if any(
                    _glob_matches(model_glob, model_id)
                    for model_id in self._managed[candidate].model_ids
                ):
                    expanded.append(f"{candidate}/{model_glob}")
        return list(dict.fromkeys(expanded))


def _retarget_allow_list(value: object, retargeter: _ProviderRetargeter) -> object:
    if not isinstance(value, list):
        return value
    expanded: list[object] = []
    for entry in value:
        expanded.extend(retargeter.scope_patterns(entry) if isinstance(entry, str) else [entry])
    return list(dict.fromkeys(expanded))


def _retarget_model_scope(value: object, retargeter: _ProviderRetargeter) -> object:
    if not isinstance(value, dict):
        return value
    scope = dict(value)
    if "allow" in scope:
        scope["allow"] = _retarget_allow_list(scope["allow"], retargeter)
    agents = scope.get("agents")
    if isinstance(agents, dict):
        scope["agents"] = {
            name: (
                {**rule, "allow": _retarget_allow_list(rule.get("allow"), retargeter)}
                if isinstance(rule, dict) and "allow" in rule
                else rule
            )
            for name, rule in agents.items()
        }
    return scope


def _retarget_role_fields(value: object, retargeter: _ProviderRetargeter) -> object:
    """Retarget ``model`` and ``defaultProvider`` on one settings block."""
    if not isinstance(value, dict):
        return value
    block = dict(value)
    model = block.get("model")
    if isinstance(model, str):
        block["model"] = retargeter.model_ref(model)
    default_provider = block.get("defaultProvider")
    if isinstance(default_provider, str):
        block["defaultProvider"] = retargeter.same_surface(default_provider) or default_provider
    return block


def _retarget_role_overrides(value: object, retargeter: _ProviderRetargeter) -> object:
    if not isinstance(value, dict):
        return value
    return {name: _retarget_role_fields(block, retargeter) for name, block in value.items()}


def _retarget_overrides_by_provider(value: object, retargeter: _ProviderRetargeter) -> object:
    """Copy each user provider's role overrides to its same-surface managed provider."""
    if not isinstance(value, dict):
        return value
    by_provider = {
        provider_id: _retarget_role_overrides(roles, retargeter)
        for provider_id, roles in value.items()
    }
    for provider_id in list(by_provider):
        managed_id = retargeter.same_surface(provider_id)
        if managed_id is not None and managed_id not in by_provider:
            by_provider[managed_id] = by_provider[provider_id]
    return by_provider


def retarget_subagent_models(
    settings: _Settings, user_agent_dir: Path, managed_dir: Path
) -> _Settings:
    """Point copied ``subagents`` model settings at the managed providers.

    :param settings: Settings copied from the user's agent dir.
    :param user_agent_dir: User Pi agent root whose ``models.json`` defines the
        provider ids the settings refer to.
    :param managed_dir: Managed agent root holding Omnigent's ``models.json``.
    :returns: *settings* with same-host provider references retargeted, or
        *settings* unchanged when no user provider has a managed counterpart.
    """
    subagents = settings.get("subagents")
    if not isinstance(subagents, dict):
        return settings
    retargeter = _ProviderRetargeter(
        _read_providers(user_agent_dir / "models.json"),
        _read_providers(managed_dir / "models.json"),
    )
    if not retargeter.active:
        return settings
    retargeted = cast(dict[str, object], _retarget_role_fields(subagents, retargeter))
    default_model = retargeted.get("defaultModel")
    if isinstance(default_model, str):
        retargeted["defaultModel"] = retargeter.model_ref(default_model)
    if "modelScope" in retargeted:
        retargeted["modelScope"] = _retarget_model_scope(retargeted["modelScope"], retargeter)
    if "agentOverrides" in retargeted:
        retargeted["agentOverrides"] = _retarget_role_overrides(
            retargeted["agentOverrides"], retargeter
        )
    if "agentOverridesByProvider" in retargeted:
        retargeted["agentOverridesByProvider"] = _retarget_overrides_by_provider(
            retargeted["agentOverridesByProvider"], retargeter
        )
    return {**settings, "subagents": retargeted}
