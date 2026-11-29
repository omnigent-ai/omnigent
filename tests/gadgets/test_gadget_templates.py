"""Share modes and link-based templates: a template grant reaches the gadget's code/ only."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.gadgets.access import TEMPLATE_ONLY
from omnigent.gadgets.service import GadgetService
from omnigent.stores.gadget_store import CapacityExceeded, Conflict, InvalidInput, NotFound
from tests.gadgets.conftest import READ, Fixture, person

COLLECTIONS = {
    "courses": {"type": "object", "properties": {"title": {"type": "string"}}},
    "lessons": {
        "type": "object",
        "properties": {"course": {"type": "string"}, "title": {"type": "string"}},
    },
    "progress": {"type": "object"},
}
REFERENCE = {
    "name": "lesson_course",
    "kind": "reference",
    "collection": "lessons",
    "field": "course",
    "target": "courses",
}
DEFAULTS = {
    "courses": [{"id": "c1", "value": {"title": "Basics"}}],
    "lessons": [{"id": "l1", "value": {"course": "c1", "title": "Welcome"}}],
}


def _deep(levels: int) -> list:  # type: ignore[type-arg]
    value: list = [1]  # type: ignore[type-arg]
    for _ in range(levels):
        value = [value]
    return value


def revision(service: GadgetService, app: dict, defaults=None, html="<main>v1</main>") -> dict:  # type: ignore[no-untyped-def]
    return service.create_revision(
        app["id"],
        {
            "html": html,
            "sdk_version": 1,
            "capabilities": ["data.read", "data.write"],
            "collections": COLLECTIONS,
            "collection_scopes": {"progress": "viewer"},
            "constraints": [REFERENCE],
            "collection_defaults": DEFAULTS if defaults is None else defaults,
        },
    )


def publish_template(gadgets: Fixture) -> dict:
    owner = gadgets.service(1)
    app = owner.create("Synthetic course")
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})
    owner.set_share_mode(app["id"], {"mode": "template"})
    # Live records the template's users must never get.
    for collection, record_id, value in (
        ("courses", "live", {}),
        ("lessons", "live-lesson", {"course": "live"}),
    ):
        owner.rpc(
            app["id"],
            app["published_revision"],
            "data.v1.create",
            {"collection": collection, "id": record_id, "value": value, "operation_id": record_id},
        )
    gadgets.access.share(app, 2, TEMPLATE_ONLY)
    return owner.get(app["id"])


def ids(service: GadgetService, app: dict, collection: str) -> list[str]:
    page = service.rpc(
        app["id"], app["published_revision"], "data.v1.list", {"collection": collection}
    )
    return [item["id"] for item in page["items"]]


def watch_reads(gadgets: Fixture, gadget_id: str) -> list[str]:
    """Every path read for one gadget from here on; ``<metadata>`` for its metadata."""
    paths: list[str] = []
    store = gadgets.store
    real_files, real_get = store.gadget_files, store.get

    def gadget_files(app_id: str):  # type: ignore[no-untyped-def]
        files = real_files(app_id)
        if app_id == gadget_id:
            inner_read, inner_page = files.read_json, files.list_page

            def read_json(path: str) -> dict:
                paths.append(path)
                return inner_read(path)

            def list_page(path: str, **kwargs):  # type: ignore[no-untyped-def]
                paths.append(path)
                return inner_page(path, **kwargs)

            files.read_json = read_json  # type: ignore[method-assign]
            files.list_page = list_page  # type: ignore[method-assign]
        return files

    def get(app_id: str):  # type: ignore[no-untyped-def]
        if app_id == gadget_id:
            paths.append("<metadata>")
        return real_get(app_id)

    store.gadget_files = gadget_files  # type: ignore[method-assign]
    store.get = get  # type: ignore[method-assign]
    return paths


def test_a_template_grantee_reaches_code_only(gadgets: Fixture) -> None:
    app = publish_template(gadgets)
    user = gadgets.service(2)
    for read in (
        lambda: user.get(app["id"]),
        lambda: user.content(app["id"]),
        lambda: user.get_revision(app["id"]),
        lambda: user.list_comments(app["id"]),
        lambda: ids(user, app, "courses"),
        lambda: user.copy(app["id"], {}),
    ):
        with pytest.raises(NotFound):
            read()

    paths = watch_reads(gadgets, app["id"])
    summary = user.template(app["template_id"])
    made = user.use_template(app["template_id"], {})

    assert summary["name"] == "Synthetic course" and summary["owner_id"] == person(1)
    assert summary["revision"]["default_records"] == {"courses": 1, "lessons": 1}
    assert paths and all(path.startswith("code/") for path in paths), paths
    assert made["owner_id"] == person(2)


def test_creating_from_a_template_copies_defaults_never_live_records(gadgets: Fixture) -> None:
    app = publish_template(gadgets)
    user = gadgets.service(2)

    made = user.use_template(app["template_id"], {"name": "My course"})

    assert made["name"] == "My course" and made["permissions"]["publish"] is True
    assert ids(user, made, "courses") == ["c1"]
    assert ids(user, made, "lessons") == ["l1"]
    assert ids(user, made, "progress") == []
    from omnigent.gadgets.documents import ImmutableDocumentStore

    source = ImmutableDocumentStore(gadgets.store.gadget_files(made["id"]), "code/state").get(
        "template", "source"
    )
    assert source is not None and source.value == {
        "template_id": app["template_id"],
        "revision_id": app["published_revision"],
    }


def test_revoking_or_deleting_the_template_leaves_gadgets_made_from_it(gadgets: Fixture) -> None:
    app = publish_template(gadgets)
    owner, user = gadgets.service(1), gadgets.service(2)
    made = user.use_template(app["template_id"], {})

    gadgets.access.forget(app["id"])
    with pytest.raises(NotFound):
        user.template(app["template_id"])
    owner.delete(app["id"])

    assert ids(user, user.get(made["id"]), "lessons") == ["l1"]


def test_share_modes_switch_only_while_unshared(gadgets: Fixture) -> None:
    owner = gadgets.service(1)
    app = owner.create("Synthetic board")
    assert app["share_mode"] == "gadget"
    gadgets.access.share(app, 2, READ)
    with pytest.raises(Conflict) as refused:
        owner.set_share_mode(app["id"], {"mode": "template"})
    assert refused.value.reason == "grants_exist"
    gadgets.access.forget(app["id"])
    assert owner.set_share_mode(app["id"], {"mode": "template"})["share_mode"] == "template"
    with pytest.raises(InvalidInput):
        owner.set_share_mode(app["id"], {"mode": "public"})


def test_a_gadget_mode_gadget_is_no_template(gadgets: Fixture) -> None:
    owner = gadgets.service(1)
    app = owner.create("Synthetic board")
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})
    gadgets.access.share(app, 2, TEMPLATE_ONLY)
    with pytest.raises(NotFound):
        gadgets.service(2).template(app["template_id"])


def test_drafts_stay_out_of_code_until_published(gadgets: Fixture) -> None:
    owner = gadgets.service(1)
    app = owner.create("Synthetic board")
    created = revision(owner, app)
    root: Path = gadgets.root / "gadgets" / app["id"] / "files"
    assert (root / "drafts" / f"{created['id']}.json").exists()
    assert not (root / "code" / "revisions" / f"{created['id']}.json").exists()

    owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})

    assert (root / "code" / "revisions" / f"{created['id']}.json").exists()
    draft = revision(owner, app, html="<main>v2</main>")
    assert not (root / "code" / "revisions" / f"{draft['id']}.json").exists()


def test_the_name_lives_in_the_settings_from_create(gadgets: Fixture) -> None:
    owner = gadgets.service(1)
    app = owner.create("First name")
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})
    owner.set_share_mode(app["id"], {"mode": "template"})
    assert owner.template(app["template_id"])["name"] == "First name"
    owner.rename(app["id"], {"name": "Second name"})
    assert owner.template(app["template_id"])["name"] == "Second name"


def test_opened_template_links_feed_shared_templates_where_shares_cant_be_listed(
    gadgets: Fixture,
) -> None:
    from tests.gadgets.test_gadget_opened import UnlistedAccess

    access = UnlistedAccess(gadgets.store)
    access.grants = gadgets.access.grants
    gadgets.access = access
    app = publish_template(gadgets)
    user = gadgets.service(2)
    assert user.templates()["items"] == []

    user.template(app["template_id"])

    listed = user.templates()["items"]
    assert [item["template_id"] for item in listed] == [app["template_id"]]
    assert listed[0]["shared_via"] == "opened"
    gadgets.access.forget(app["id"])
    assert user.templates()["items"] == []


@pytest.mark.parametrize(
    ("defaults", "match"),
    [
        ({"missing": []}, "not declared"),
        ({"progress": [{"id": "p", "value": {}}]}, "per viewer"),
        ({"courses": [{"id": "c1", "value": {"title": 7}}]}, "schema"),
        ({"courses": [{"id": "c1", "value": {}}, {"id": "c1", "value": {}}]}, "twice"),
        ({"lessons": [{"id": "l1", "value": {"course": "nowhere"}}]}, "among the defaults"),
        # Values the record store itself would refuse, so a template could never be used.
        ({"courses": [{"id": "c1", "value": {"title": "x" * 33_000}}]}, "bytes"),
        ({"courses": [{"id": "c1", "value": {"n": 2**60}}]}, "integers"),
        ({"courses": [{"id": "c1", "value": {"n": _deep(20)}}]}, "deep|nest|depth"),
    ],
)
def test_defaults_must_fit_the_revision(gadgets: Fixture, defaults: dict, match: str) -> None:
    owner = gadgets.service(1)
    app = owner.create("Synthetic course")
    with pytest.raises(InvalidInput, match=match):
        revision(owner, app, defaults=defaults)


def test_defaults_are_bounded(gadgets: Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.gadgets import service as service_module

    monkeypatch.setattr(service_module, "MAX_DEFAULT_RECORDS", 1)
    owner = gadgets.service(1)
    with pytest.raises(CapacityExceeded):
        revision(owner, owner.create("Synthetic course"))


def test_default_unique_values_compare_as_live_records_do(gadgets: Fixture) -> None:
    owner = gadgets.service(1)
    app = owner.create("Synthetic course")
    unique = {"name": "one_rank", "kind": "unique", "collection": "courses", "fields": ["rank"]}

    def with_rule(values: list) -> dict:  # type: ignore[type-arg]
        return owner.create_revision(
            app["id"],
            {
                "html": "<main>v1</main>",
                "sdk_version": 1,
                "capabilities": ["data.read"],
                "collections": {"courses": {"type": "object", "properties": {"rank": {}}}},
                "constraints": [unique],
                "collection_defaults": {
                    "courses": [{"id": f"c{n}", "value": value} for n, value in enumerate(values)]
                },
            },
        )

    # 1 and 1.0 are one value, as the live rule says.
    with pytest.raises(InvalidInput):
        with_rule([{"rank": 1}, {"rank": 1.0}])
    # Records without the field (or with null) hold no value, as live ones don't.
    with_rule([{"rank": None}, {"rank": None}, {}])


def test_a_malformed_default_reference_is_invalid_input_not_an_error(gadgets: Fixture) -> None:
    owner = gadgets.service(1)
    app = owner.create("Synthetic course")
    loose = {"type": "object", "properties": {"course": {}}}
    with pytest.raises(InvalidInput, match="among the defaults"):
        owner.create_revision(
            app["id"],
            {
                "html": "<main>v1</main>",
                "sdk_version": 1,
                "capabilities": ["data.read"],
                "collections": {"courses": {"type": "object"}, "lessons": loose},
                "constraints": [REFERENCE],
                # An array isn't a record ID, as for live records.
                "collection_defaults": {"lessons": [{"id": "l1", "value": {"course": ["c1"]}}]},
            },
        )


@pytest.mark.parametrize("derived", [False, True])
def test_starter_collections_from_an_earlier_client_are_refused_not_ignored(
    gadgets: Fixture, derived: bool
) -> None:
    owner = gadgets.service(1)
    app = owner.create("Synthetic course")
    full = {
        "html": "<main/>",
        "sdk_version": 1,
        "capabilities": [],
        "collections": {"courses": {"type": "object"}},
    }
    body = (
        {
            "base_revision_id": owner.create_revision(app["id"], full)["id"],
            "html": "<main>2</main>",
        }
        if derived
        else full
    )
    with pytest.raises(InvalidInput, match="replaced by collection_defaults"):
        owner.create_revision(app["id"], {**body, "starter_collections": ["courses"]})


def test_a_shelf_that_cant_be_written_never_fails_a_template_read(
    gadgets: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.gadgets import service as service_module
    from tests.gadgets.test_gadget_opened import UnlistedAccess

    access = UnlistedAccess(gadgets.store)
    access.grants = gadgets.access.grants
    gadgets.access = access
    kept, revoked = publish_template(gadgets), publish_template(gadgets)
    user = gadgets.service(2)
    user.template(kept["template_id"])
    user.template(revoked["template_id"])
    gadgets.access.forget(revoked["id"])

    def full_disk(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(service_module.GadgetService, "_save_shelf", full_disk)
    # Recording fails quietly, and so does pruning, which still leaves the revoked one out.
    assert user.template(kept["template_id"])["template_id"] == kept["template_id"]
    assert [item["template_id"] for item in user.templates()["items"]] == [kept["template_id"]]


def test_a_template_being_published_stays_on_the_recipients_list(
    gadgets: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listed while a publish has moved its pointer but not yet copied the revision out of
    drafts/, a template is skipped for now, not forgotten."""
    from omnigent.gadgets import service as service_module
    from tests.gadgets.test_gadget_opened import UnlistedAccess

    access = UnlistedAccess(gadgets.store)
    access.grants = gadgets.access.grants
    gadgets.access = access
    app = publish_template(gadgets)
    owner, user = gadgets.service(1), gadgets.service(2)
    user.template(app["template_id"])
    newer = revision(owner, app, html="<main>v2</main>")
    real_promote = service_module.GadgetService._promote_draft
    monkeypatch.setattr(service_module.GadgetService, "_promote_draft", lambda *args: None)
    owner.publish(app["id"], {"revision_id": newer["id"], "if_version": app["version"]})

    assert user.templates()["items"] == []

    # While the copy keeps failing (a full disk), the gadget itself still serves its draft.
    def full_disk(*args):  # type: ignore[no-untyped-def]
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(service_module.GadgetService, "_promote_draft", full_disk)
    for _ in range(2):
        assert owner.content(app["id"])["html"] == "<main>v2</main>"
    monkeypatch.setattr(service_module.GadgetService, "_promote_draft", real_promote)
    # The next read of the gadget finishes the publish; the template is listed again.
    owner.content(app["id"])
    assert [item["template_id"] for item in user.templates()["items"]] == [app["template_id"]]


def test_shared_templates_page_without_skipping_when_one_becomes_unavailable(
    gadgets: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.gadgets import service as service_module
    from tests.gadgets.test_gadget_opened import UnlistedAccess

    access = UnlistedAccess(gadgets.store)
    access.grants = gadgets.access.grants
    gadgets.access = access
    apps = [publish_template(gadgets) for _ in range(3)]
    user = gadgets.service(2)
    clock = iter(range(1000, 1010))
    monkeypatch.setattr(service_module.time, "time", lambda: next(clock))
    for app in reversed(apps):  # Opened last is listed first: A, B, C.
        user.template(app["template_id"])
    a, b, c = (app["template_id"] for app in apps)

    first = user.templates(limit=1)
    assert [item["template_id"] for item in first["items"]] == [a]
    # A becomes unavailable for a while (a publish finishing).
    real = service_module.GadgetService._template

    def busy_a(self, template_id):  # type: ignore[no-untyped-def]
        if template_id == a:
            raise service_module.Conflict("busy", reason="busy")
        return real(self, template_id)

    monkeypatch.setattr(service_module.GadgetService, "_template", busy_a)
    seen, cursor = [], first["next_cursor"]
    while cursor is not None:
        page = user.templates(limit=1, cursor=cursor)
        seen += [item["template_id"] for item in page["items"]]
        cursor = page["next_cursor"]
    assert seen == [b, c]


def test_a_rename_that_stops_between_its_writes_is_repaired_on_the_next_read(
    gadgets: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.gadgets import service as service_module

    owner = gadgets.service(1)
    app = owner.create("First name")
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})
    owner.set_share_mode(app["id"], {"mode": "template"})
    real = service_module.GadgetService._save_settings

    def fail_name(self, gadget, **changes):  # type: ignore[no-untyped-def]
        if "name" in changes:
            raise OSError("synthetic failure after the metadata was renamed")
        return real(self, gadget, **changes)

    monkeypatch.setattr(service_module.GadgetService, "_save_settings", fail_name)
    with pytest.raises(OSError):
        owner.rename(app["id"], {"name": "Second name"})
    monkeypatch.setattr(service_module.GadgetService, "_save_settings", real)

    assert owner.get(app["id"])["name"] == "Second name"
    assert owner.template(app["template_id"])["name"] == "Second name"


def test_a_rename_waits_out_another_change_holding_the_gadget(gadgets: Fixture) -> None:
    import threading

    owner = gadgets.service(1)
    app = owner.create("First name")
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with gadgets.store.gadget_files(app["id"]).exclusive("lifecycle"):
            held.set()
            release.wait(timeout=10)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(timeout=10)
    try:
        with pytest.raises(Conflict):
            owner.rename(app["id"], {"name": "Second name"})
    finally:
        release.set()
        holder.join()
    assert owner.get(app["id"])["name"] == "First name"


def test_template_reads_lock_what_full_scope_writers_lock(gadgets: Fixture) -> None:
    from omnigent.stores.gadget_store import PrefixedFiles

    names: list[str] = []
    files = gadgets.store.gadget_files(gadgets.service(1).create("Board")["id"])
    real = files.exclusive

    def exclusive(name: str):  # type: ignore[no-untyped-def]
        names.append(name)
        return real(name)

    files.exclusive = exclusive  # type: ignore[method-assign]
    with PrefixedFiles(files, "code").exclusive("state/settings"):
        pass
    assert names == ["code/state/settings"]


def test_a_stale_read_never_undoes_a_finished_rename(gadgets: Fixture) -> None:
    owner = gadgets.service(1)
    app = owner.create("First name")
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})
    owner.set_share_mode(app["id"], {"mode": "template"})
    stale = gadgets.store.get(app["id"])  # Read with the first name.
    owner.rename(app["id"], {"name": "Second name"})

    # A read that resolved the gadget before the rename repairs nothing back.
    owner._reconciled_settings(stale)

    assert owner.template(app["template_id"])["name"] == "Second name"


def test_an_owner_opening_their_own_link_doesnt_list_it_as_shared(gadgets: Fixture) -> None:
    from tests.gadgets.test_gadget_opened import UnlistedAccess

    access = UnlistedAccess(gadgets.store)
    gadgets.access = access
    owner = gadgets.service(1)
    app = owner.create("Mine")
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})

    owner.template(app["template_id"])

    assert owner.templates()["items"] == []
    assert owner._shelf.get("templates", "all") is None
