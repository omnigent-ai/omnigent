"""Tests for host identity management (config.yaml host section)."""

from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest
import yaml

from omnigent.host import identity as identity_module
from omnigent.host.identity import (
    HOST_SLICE_KEY_ENABLED_ENV_VAR,
    export_configured_slice_key,
    host_identity_env_override_active,
    load_host_identity_if_present,
    load_or_create_host_identity,
    record_registered_host_name,
    reset_host_id,
)


@pytest.fixture
def config_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read identities from config.yaml regardless of the ambient managed-host env."""
    monkeypatch.delenv("OMNIGENT_HOST_ID", raising=False)
    monkeypatch.delenv("OMNIGENT_HOST_NAME", raising=False)


def _set_hostname(monkeypatch: pytest.MonkeyPatch, hostname: str) -> None:
    monkeypatch.setattr(identity_module.socket, "gethostname", lambda: hostname)


def test_create_identity_when_no_config(tmp_path: Path) -> None:
    """
    Verify that load_or_create generates a host section in config.yaml
    when the file does not exist.

    If the file is missing after the call, the write path is broken.
    If host_id doesn't match the format, the UUID generation is wrong.
    """
    config_path = tmp_path / "config.yaml"
    identity = load_or_create_host_identity(config_path)

    assert config_path.exists(), "config.yaml should be created on first call"
    # host_id format: a bare 32-char hex uuid4 (no prefix).
    assert len(identity.host_id) == 32, (
        f"host_id should be a bare 32-char hex uuid, got {identity.host_id!r}"
    )
    int(identity.host_id, 16)  # raises ValueError if not valid hex

    # Name defaults to machine hostname.
    assert identity.name == socket.gethostname()


def test_default_config_path_honors_config_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default identity lookup must stay inside ``OMNIGENT_CONFIG_HOME``."""
    from omnigent.host import identity as identity_module

    fallback_path = tmp_path / "fallback" / "config.yaml"
    fallback_path.parent.mkdir(parents=True)
    fallback_path.write_text(
        yaml.safe_dump(
            {
                "host": {
                    "host_id": "d6d0ccebce7b4b706d21e23696bb462a",
                    "name": "fallback-host",
                }
            }
        )
    )
    config_home = tmp_path / "isolated"
    monkeypatch.setattr(identity_module, "CONFIG_PATH", fallback_path)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))

    identity = load_or_create_host_identity()

    assert identity.name == socket.gethostname()
    assert (config_home / "config.yaml").exists()
    assert yaml.safe_load(fallback_path.read_text())["host"]["name"] == "fallback-host"


def test_load_existing_identity(tmp_path: Path) -> None:
    """
    Verify that load_or_create reads the host section from an
    existing config.yaml.

    If the returned identity doesn't match the file contents,
    the YAML parsing is broken.
    """
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "server": "http://example.com",
                "host": {"host_id": "d6d0ccebce7b4b706d21e23696bb462a", "name": "my-laptop"},
            }
        )
    )

    identity = load_or_create_host_identity(config_path)

    assert identity.host_id == "d6d0ccebce7b4b706d21e23696bb462a"
    assert identity.name == "my-laptop"


def test_identity_stable_across_calls(tmp_path: Path) -> None:
    """
    Verify that calling load_or_create twice returns the same
    host_id (the file is read, not regenerated).

    If host_id changes, the function is ignoring the existing
    host section and generating a fresh UUID every time.
    """
    config_path = tmp_path / "config.yaml"
    first = load_or_create_host_identity(config_path)
    second = load_or_create_host_identity(config_path)

    assert first.host_id == second.host_id, (
        "host_id should be stable across calls — the host section "
        "should be read on the second call, not regenerated"
    )
    assert first.name == second.name


def test_create_preserves_existing_config(tmp_path: Path) -> None:
    """
    Verify that adding the host section doesn't clobber existing
    config keys like server and profile.

    If existing keys are lost, the yaml.safe_dump is overwriting
    instead of merging.
    """
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"server": "http://example.com", "profile": "oss"}))

    identity = load_or_create_host_identity(config_path)

    with open(config_path) as f:
        data = yaml.safe_load(f)

    # Host section was added.
    assert data["host"]["host_id"] == identity.host_id
    assert data["host"]["name"] == identity.name
    # Existing keys preserved.
    assert data["server"] == "http://example.com", (
        "Existing 'server' key should survive host section creation"
    )
    assert data["profile"] == "oss", "Existing 'profile' key should survive host section creation"


def test_name_only_config_gets_generated_host_id(tmp_path: Path) -> None:
    """
    A config.yaml that names the host but omits host_id should keep the
    provided name and get a freshly generated host_id — the name must
    not be clobbered by the machine hostname.

    If the name comes back as the hostname, the partial section was
    discarded instead of completed.
    """
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump({"server": "http://example.com", "host": {"name": "my-custom-host"}})
    )

    identity = load_or_create_host_identity(config_path)

    assert identity.name == "my-custom-host", (
        "provided host name must be preserved, not replaced by the hostname"
    )
    assert len(identity.host_id) == 32, "a host_id should be generated when absent"
    int(identity.host_id, 16)  # raises ValueError if not valid hex

    # The generated id is persisted so it's stable across calls.
    with open(config_path) as f:
        data = yaml.safe_load(f)
    assert data["host"]["host_id"] == identity.host_id
    assert data["host"]["name"] == "my-custom-host"
    assert data["server"] == "http://example.com", "existing keys must survive"


def test_name_only_config_host_id_stable_across_calls(tmp_path: Path) -> None:
    """
    Once a host_id is generated for a name-only config, a second call
    must return the same id (the persisted section is read, not
    regenerated).
    """
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"host": {"name": "my-custom-host"}}))

    first = load_or_create_host_identity(config_path)
    second = load_or_create_host_identity(config_path)

    assert first.host_id == second.host_id
    assert first.name == second.name == "my-custom-host"


def test_env_override_returns_identity_without_touching_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A server-managed sandbox host gets its identity from env vars and
    must not read or write config.yaml (managed sandboxes are
    disposable; the server owns their identity).
    """
    monkeypatch.setenv("OMNIGENT_HOST_ID", "329c39d03aad39ccf2f8597d596676bd")
    monkeypatch.setenv("OMNIGENT_HOST_NAME", "managed-env")
    config_path = tmp_path / "config.yaml"

    identity = load_or_create_host_identity(config_path)

    assert identity.host_id == "329c39d03aad39ccf2f8597d596676bd"
    assert identity.name == "managed-env"
    assert identity.refreshed_name is None
    # The identity file must not be materialized by the env path.
    assert not config_path.exists()


def test_env_override_requires_both_vars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Setting only one identity env var is a launcher bug — fail loud
    instead of mixing a server-chosen id with a generated name.
    """
    monkeypatch.setenv("OMNIGENT_HOST_ID", "329c39d03aad39ccf2f8597d596676bd")
    monkeypatch.delenv("OMNIGENT_HOST_NAME", raising=False)

    with pytest.raises(ValueError, match="must be set together"):
        load_or_create_host_identity(tmp_path / "config.yaml")


def test_env_non_uuid_host_id_raises_actionable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A non-UUID OMNIGENT_HOST_ID must fail loud and locally with an
    actionable message — not sail through to be refused remotely by the
    tunnel as an opaque 403. Regression for the customer-reported case
    where host_id was a human-readable name.
    """
    monkeypatch.setenv("OMNIGENT_HOST_ID", "superagent-databricks-host")
    monkeypatch.setenv("OMNIGENT_HOST_NAME", "supercell")

    with pytest.raises(ValueError) as excinfo:
        load_or_create_host_identity(tmp_path / "config.yaml")

    msg = str(excinfo.value)
    assert "OMNIGENT_HOST_ID" in msg, "error must name the env var to fix"
    assert "UUID" in msg, "error must state host ids are UUIDs"
    assert "superagent-databricks-host" in msg, "error must echo the bad value"


def test_env_dashed_uuid_host_id_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A canonical dashed uuid is accepted (it resolves to the same host bytes
    the server stores, whether or not the client canonicalises the string)."""
    from omnigent.db.db_models import uuid_to_bytes

    dashed = "329c39d0-3aad-39cc-f2f8-597d596676bd"
    monkeypatch.setenv("OMNIGENT_HOST_ID", dashed)
    monkeypatch.setenv("OMNIGENT_HOST_NAME", "managed-env")

    identity = load_or_create_host_identity(tmp_path / "config.yaml")

    assert uuid_to_bytes(identity.host_id) == uuid_to_bytes(dashed)


def test_env_legacy_prefixed_host_id_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A legacy ``host_<hex>`` id is accepted and normalised to bare hex."""
    monkeypatch.setenv("OMNIGENT_HOST_ID", "host_329c39d03aad39ccf2f8597d596676bd")
    monkeypatch.setenv("OMNIGENT_HOST_NAME", "managed-env")

    identity = load_or_create_host_identity(tmp_path / "config.yaml")

    assert identity.host_id == "329c39d03aad39ccf2f8597d596676bd"


@pytest.mark.parametrize(
    "configured_host_id",
    [
        "329c39d0-3aad-39cc-f2f8-597d596676bd",
        "host_329c39d03aad39ccf2f8597d596676bd",
    ],
)
def test_config_uuid_host_id_normalized(tmp_path: Path, configured_host_id: str) -> None:
    """Dashed and legacy-prefixed config ids resolve to the same bare UUID."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump({"host": {"host_id": configured_host_id, "name": "my-laptop"}})
    )

    identity = load_or_create_host_identity(config_path)

    assert identity.host_id == "329c39d03aad39ccf2f8597d596676bd"


def test_config_non_uuid_host_id_raises_actionable(tmp_path: Path) -> None:
    """
    A non-UUID host_id persisted in config.yaml is rejected with a message
    that points at the config file, not silently forwarded to the server.
    """
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump({"host": {"host_id": "not-a-uuid", "name": "my-laptop"}})
    )

    with pytest.raises(ValueError) as excinfo:
        load_or_create_host_identity(config_path)

    msg = str(excinfo.value)
    assert "UUID" in msg
    assert str(config_path) in msg, "error must name the config file to fix"
    assert "not-a-uuid" in msg


def test_if_present_env_non_uuid_host_id_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """The read-only sibling is TOLERANT: a malformed env host_id yields None, not
    a raise. This path is the passive slice-key fallback every request's header
    builder funnels through, so a bad id must degrade to "no slice key" rather
    than crash unrelated commands — the fail-fast lives on the connect path
    (load_or_create_host_identity)."""
    monkeypatch.setenv("OMNIGENT_HOST_ID", "superagent-databricks-host")
    monkeypatch.setenv("OMNIGENT_HOST_NAME", "supercell")

    assert load_host_identity_if_present(Path("/nonexistent/config.yaml")) is None


def test_if_present_config_non_uuid_host_id_returns_none(tmp_path: Path) -> None:
    """A bad host_id in config.yaml also degrades to None on the read-only path,
    for the same reason as the env override above."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump({"host": {"host_id": "not-a-uuid", "name": "my-laptop"}})
    )

    assert load_host_identity_if_present(config_path) is None


@pytest.mark.usefixtures("config_identity")
def test_generated_name_follows_a_hostname_change_once_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-provisioned box asks to use its new hostname, and saves it only once registered."""
    config_path = tmp_path / "config.yaml"
    _set_hostname(monkeypatch, "ip-10-90-45-193")
    first = load_or_create_host_identity(config_path)
    assert first.refreshed_name is None

    _set_hostname(monkeypatch, "ip-10-90-37-46")
    saved = config_path.read_text()
    stale = load_or_create_host_identity(config_path)

    assert (stale.host_id, stale.name) == (first.host_id, "ip-10-90-45-193")
    assert stale.refreshed_name == "ip-10-90-37-46"
    assert config_path.read_text() == saved, "loading must not rename before the server accepts"

    assert record_registered_host_name("ip-10-90-37-46", loaded_name=stale.name, path=config_path)
    renamed = load_or_create_host_identity(config_path)
    assert (renamed.host_id, renamed.name) == (first.host_id, "ip-10-90-37-46")
    assert renamed.refreshed_name is None


@pytest.mark.usefixtures("config_identity")
@pytest.mark.parametrize(
    ("host_section", "refreshed_name"),
    [
        ({"name": "ip-10-90-45-193"}, "ip-10-90-37-46"),
        ({"name": "ip-172-31-5-9.ec2.internal"}, "ip-10-90-37-46"),
        ({"name": "ip-10-90-37-46"}, None),
        ({"name": "my-laptop"}, None),
        ({"name": "ip-10-90-45-193-dev"}, None),
        ({"name": "ip-999-90-45-193"}, None),
        ({"name": "ip-8-8-8-8"}, None),
        ({"name": "ip-10-90-45-193", "name_from_hostname": None}, None),
        ({"name": "build-box", "name_from_hostname": "ip-10-90-45-193"}, None),
    ],
    ids=[
        "legacy-ec2",
        "legacy-ec2-domain",
        "hostname-unchanged",
        "chosen-name",
        "ec2-like-suffix",
        "invalid-octet",
        "public-address",
        "explicit-ec2-shaped",
        "edited-after-generation",
    ],
)
def test_only_hostname_derived_names_request_a_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_section: dict[str, object],
    refreshed_name: str | None,
) -> None:
    """Configs from before the marker refresh only EC2 private-IP names; chosen names stay."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"host": {"host_id": "a" * 32, **host_section}}))
    _set_hostname(monkeypatch, "ip-10-90-37-46")

    identity = load_or_create_host_identity(config_path)

    assert identity.name == host_section["name"]
    assert identity.refreshed_name == refreshed_name


@pytest.mark.parametrize(
    "host_section",
    [{"name": "build-box"}, {"name": "ip-10-90-45-193", "name_from_hostname": None}],
    ids=["renamed", "made-explicit"],
)
def test_record_registered_host_name_keeps_a_change_made_meanwhile(
    tmp_path: Path, host_section: dict[str, object]
) -> None:
    """The save is skipped once config.yaml no longer holds the generated name the host loaded."""
    config_path = tmp_path / "config.yaml"
    edited = yaml.safe_dump({"host": {"host_id": "a" * 32, **host_section}})
    config_path.write_text(edited)

    assert not record_registered_host_name(
        "ip-10-90-37-46", loaded_name="ip-10-90-45-193", path=config_path
    )
    assert config_path.read_text() == edited


def test_record_registered_host_name_writes_through_a_symlink(tmp_path: Path) -> None:
    """A symlinked config.yaml stays a symlink, and its target keeps every other key."""
    target = tmp_path / "dotfiles" / "omnigent.yaml"
    target.parent.mkdir()
    target.write_text(
        yaml.safe_dump(
            {"server": "https://example.com", "host": {"host_id": "a" * 32, "name": "ip-10-1-2-3"}}
        )
    )
    config_path = tmp_path / "config.yaml"
    config_path.symlink_to(target)

    assert record_registered_host_name("ip-10-1-2-4", loaded_name="ip-10-1-2-3", path=config_path)

    assert config_path.is_symlink()
    assert yaml.safe_load(target.read_text()) == {
        "server": "https://example.com",
        "host": {"host_id": "a" * 32, "name": "ip-10-1-2-4", "name_from_hostname": "ip-10-1-2-4"},
    }


def test_reset_host_id_mints_fresh_id_and_keeps_name(tmp_path: Path) -> None:
    """Resetting replaces host_id but preserves the host name and other config.

    This is the recovery path for a host registration owned by another
    identity (HTTP 409): the machine must come back as a NEW host id while
    keeping its human-readable name and unrelated config keys.
    """
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "host": {"host_id": "a" * 32, "name": "my-laptop"},
                "server": "https://example.databricksapps.com",
            }
        )
    )

    old_id, new_id = reset_host_id(config_path)

    assert old_id == "a" * 32
    assert new_id != old_id
    assert len(new_id) == 32
    int(new_id, 16)  # raises ValueError if not valid hex

    cfg = yaml.safe_load(config_path.read_text())
    assert cfg["host"]["host_id"] == new_id
    assert cfg["host"]["name"] == "my-laptop", "reset must not clobber the host name"
    assert cfg["server"] == "https://example.databricksapps.com", (
        "reset must not touch unrelated config keys"
    )


@pytest.mark.usefixtures("config_identity")
def test_reset_host_id_without_existing_identity_creates_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resetting on a machine with no persisted identity still yields a valid one."""
    config_path = tmp_path / "config.yaml"
    _set_hostname(monkeypatch, "build-box")

    old_id, new_id = reset_host_id(config_path)

    assert old_id is None
    assert len(new_id) == 32
    cfg = yaml.safe_load(config_path.read_text())
    assert cfg["host"]["host_id"] == new_id
    assert cfg["host"]["name"] == "build-box"
    _set_hostname(monkeypatch, "build-box-2")
    assert load_or_create_host_identity(config_path).refreshed_name == "build-box-2"


def test_reset_host_id_next_load_returns_the_new_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a reset, the normal load path picks up the fresh id."""
    # The load path honors the managed-host env override; clear it so the
    # test reads the file identity regardless of the ambient environment.
    monkeypatch.delenv("OMNIGENT_HOST_ID", raising=False)
    monkeypatch.delenv("OMNIGENT_HOST_NAME", raising=False)
    config_path = tmp_path / "config.yaml"
    before = load_or_create_host_identity(config_path)

    _old, new_id = reset_host_id(config_path)
    after = load_or_create_host_identity(config_path)

    assert after.host_id == new_id
    assert after.host_id != before.host_id
    assert after.name == before.name


def test_reset_host_id_write_is_atomic_and_preserves_config_on_dump_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure mid-write leaves the original config intact, not truncated.

    reset-id is a recovery command run when things are already broken, so a
    crash while serializing the new config must not destroy the existing one.
    The atomic temp-file-plus-rename write guarantees the target is only
    replaced once the new content is fully written.
    """
    config_path = tmp_path / "config.yaml"
    original = yaml.safe_dump({"host": {"host_id": "a" * 32, "name": "my-laptop"}})
    config_path.write_text(original)

    # Blow up during serialization, after the target still holds the original.
    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr("omnigent.host.identity.yaml.safe_dump", _boom)

    with pytest.raises(RuntimeError, match="disk full"):
        reset_host_id(config_path)

    # The original config survives untouched, and no temp file is left behind.
    assert config_path.read_text() == original
    leftovers = [p for p in tmp_path.iterdir() if p.name != "config.yaml"]
    assert leftovers == [], f"atomic write left temp files behind: {leftovers}"


def test_host_identity_env_override_active_reflects_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The override predicate is true when either identity env var is set.

    ``reset_host_id`` writes the config file, but the load path returns the
    env identity without reading it — so the CLI must detect the override and
    refuse rather than report a reset that the next load would ignore.
    """
    monkeypatch.delenv("OMNIGENT_HOST_ID", raising=False)
    monkeypatch.delenv("OMNIGENT_HOST_NAME", raising=False)
    assert host_identity_env_override_active() is False

    monkeypatch.setenv("OMNIGENT_HOST_ID", "b" * 32)
    assert host_identity_env_override_active() is True

    monkeypatch.delenv("OMNIGENT_HOST_ID", raising=False)
    monkeypatch.setenv("OMNIGENT_HOST_NAME", "managed-host")
    assert host_identity_env_override_active() is True


@pytest.mark.parametrize(
    ("env", "config", "expected"),
    [
        (None, {"host": {"slice_key_enabled": True}}, "1"),
        (None, {"host": {"slice_key_enabled": False}}, "0"),
        (None, {"host": {"name": "box"}}, None),
        (None, {"host": {"slice_key_enabled": "yes"}}, None),
        (None, "host: [unclosed", None),
        ("0", {"host": {"slice_key_enabled": True}}, "0"),
    ],
)
def test_export_configured_slice_key_defers_to_the_env_var(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env: str | None,
    config: dict[str, object] | str,
    expected: str | None,
) -> None:
    """
    The config's boolean ``host.slice_key_enabled`` becomes the env var, unless
    one is set; a non-boolean value or malformed YAML exports nothing.
    """
    path = tmp_path / "config.yaml"
    path.write_text(config if isinstance(config, str) else yaml.safe_dump(config))
    # Set first so teardown restores the variable the export may write.
    monkeypatch.setenv(HOST_SLICE_KEY_ENABLED_ENV_VAR, env or "")
    if env is None:
        monkeypatch.delenv(HOST_SLICE_KEY_ENABLED_ENV_VAR)

    export_configured_slice_key(path)

    assert os.environ.get(HOST_SLICE_KEY_ENABLED_ENV_VAR) == expected
