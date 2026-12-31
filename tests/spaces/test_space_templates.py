"""Share modes and link-based templates: a template grant reaches the space's code/ only."""

from __future__ import annotations

import contextlib
import io
import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from omnigent.spaces.access import FULL_ACCESS, TEMPLATE_ONLY
from omnigent.spaces.documents import ImmutableDocumentStore
from omnigent.spaces.service import SpaceError, SpaceService, SpaceViewer
from omnigent.stores.space_store import (
    AccessWithheld,
    CapacityExceeded,
    Conflict,
    CorruptData,
    InvalidInput,
    NotFound,
)
from tests._helpers.file_access import posix_path, record_file_access
from tests.spaces.conftest import (
    EDIT,
    ON_PRODUCTION_HANDLES,
    READ,
    Fixture,
    person,
)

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


def revision(service: SpaceService, app: dict, defaults=None, html="<main>v1</main>") -> dict:  # type: ignore[no-untyped-def]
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


def publish_template(spaces: Fixture) -> dict:
    owner = spaces.service(1)
    app = owner.create("Synthetic course", as_template=True)
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})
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
    spaces.access.share(app, 2, TEMPLATE_ONLY)
    return owner.get(app["id"])


def ids(service: SpaceService, app: dict, collection: str) -> list[str]:
    page = service.rpc(
        app["id"], app["published_revision"], "data.v1.list", {"collection": collection}
    )
    return [item["id"] for item in page["items"]]


def watch_reads(spaces: Fixture, space_id: str) -> list[str]:
    """Every path read for one space from here on; ``<metadata>`` for its metadata."""
    paths: list[str] = []
    store = spaces.store
    real_files, real_get = store.space_files, store.get

    def space_files(app_id: str):  # type: ignore[no-untyped-def]
        files = real_files(app_id)
        if app_id == space_id:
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
        if app_id == space_id:
            paths.append("<metadata>")
        return real_get(app_id)

    store.space_files = space_files  # type: ignore[method-assign]
    store.get = get  # type: ignore[method-assign]
    return paths


def test_a_template_grantee_reaches_code_only(spaces: Fixture) -> None:
    app = publish_template(spaces)
    user = spaces.service(2)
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

    paths = watch_reads(spaces, app["id"])
    summary = user.template(app["template_id"])
    made = user.use_template(app["template_id"], {})

    assert summary["name"] == "Synthetic course" and summary["owner_id"] == person(1)
    assert summary["revision"]["default_records"] == {"courses": 1, "lessons": 1}
    assert paths and all(path.startswith("code/") for path in paths), paths
    assert made["owner_id"] == person(2)


NAMES = {person(1): "Ada Lovelace", person(2): "Grace Hopper", person(3): "Sam Doe"}
# How an agent is told who wrote a record that came with a copy.
COPIED = {"you": False, "name": None, "copied": True}


def named(spaces: Fixture, user: int) -> SpaceService:
    return SpaceService(
        spaces.store,
        spaces.access,
        SpaceViewer(person(user)),
        display_names=lambda ids: {i: NAMES.get(i, i) for i in ids},
    )


def test_creating_from_a_template_copies_defaults_never_live_records(spaces: Fixture) -> None:
    app = publish_template(spaces)
    user = spaces.service(2)

    made = user.use_template(app["template_id"], {"name": "My course"})

    assert made["name"] == "My course" and made["permissions"]["publish"] is True
    assert ids(user, made, "courses") == ["c1"]
    assert ids(user, made, "lessons") == ["l1"]
    assert ids(user, made, "progress") == []
    from omnigent.spaces.documents import ImmutableDocumentStore

    source = ImmutableDocumentStore(spaces.store.space_files(made["id"]), "code/state").get(
        "template", "source"
    )
    assert source is not None and source.value == {
        "template_id": app["template_id"],
        "revision_id": app["published_revision"],
        "template_name": "Synthetic course",
        "publisher": person(1),
    }
    # Read back by name, for a space page and for an agent; an ordinary space has none, and
    # the publisher is the one the store recorded.
    shown = named(spaces, 2).get(made["id"])["origin"]
    assert shown == {**source.value, "publisher_name": "Ada Lovelace"}
    assert named(spaces, 2).describe(made["id"])["origin"] == shown
    assert spaces.service(1).get(app["id"])["origin"] is None
    # Made again as its user, the guide's author is not the publisher but the text is copied:
    # the label says "you" while origin names the template's publisher.
    described = named(spaces, 2).describe(made["id"])
    assert described["publisher_label"] == {"you": True}
    assert described["origin"]["publisher_name"] == "Ada Lovelace"
    assert "copied from someone else" in described["publisher_note"]
    # The defaults are the template's text, not the user's, though the user's copy wrote them.
    lessons = named(spaces, 2).rpc(
        made["id"],
        made["published_revision"],
        "data.v1.list",
        {"collection": "lessons"},
        for_agent=True,
    )
    assert [item["authors"] for item in lessons["items"]] == [
        {"created_by": COPIED, "updated_by": COPIED}
    ]
    assert "marked copied" in lessons["authors_note"]


def test_revoking_or_deleting_the_template_leaves_spaces_made_from_it(spaces: Fixture) -> None:
    app = publish_template(spaces)
    owner, user = spaces.service(1), spaces.service(2)
    made = user.use_template(app["template_id"], {})

    spaces.access.forget(app["id"])
    with pytest.raises(NotFound):
        user.template(app["template_id"])
    owner.delete(app["id"])

    assert ids(user, user.get(made["id"]), "lessons") == ["l1"]


def test_the_share_mode_is_fixed_at_creation(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = owner.create("Synthetic board")
    assert app["share_mode"] == "space"
    assert owner.create("Synthetic course", as_template=True)["share_mode"] == "template"
    # Refused whether or not it is shared; naming the mode it already has changes nothing.
    with pytest.raises(Conflict) as refused:
        owner.set_share_mode(app["id"], {"mode": "template"})
    assert refused.value.reason == "mode_fixed"
    spaces.access.share(app, 2, READ)
    with pytest.raises(Conflict) as refused:
        owner.set_share_mode(app["id"], {"mode": "template"})
    assert refused.value.reason == "mode_fixed"
    assert owner.set_share_mode(app["id"], {"mode": "space"})["share_mode"] == "space"
    with pytest.raises(InvalidInput):
        owner.set_share_mode(app["id"], {"mode": "public"})


def test_as_template_must_be_a_boolean(spaces: Fixture) -> None:
    with pytest.raises(InvalidInput):
        spaces.service(1).create("Synthetic course", as_template="yes")


def test_an_agent_cannot_publish_a_template_but_its_owner_can(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = owner.create("Synthetic course", as_template=True)
    created = revision(owner, app)
    body = {"revision_id": created["id"], "if_version": None}
    with pytest.raises(SpaceError) as refused:
        owner.publish(app["id"], body, from_agent=True)
    assert refused.value.status == 403 and refused.value.code == "PERMISSION_DENIED"
    assert owner.get(app["id"])["published_revision"] is None

    published = owner.publish(app["id"], body)
    assert published["published_revision"] == created["id"]


def test_an_agent_still_publishes_a_space(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = owner.create("Synthetic board")
    created = revision(owner, app)
    published = owner.publish(
        app["id"], {"revision_id": created["id"], "if_version": None}, from_agent=True
    )
    assert published["published_revision"] == created["id"]


def test_using_a_template_without_sample_data_starts_with_no_records(spaces: Fixture) -> None:
    app = publish_template(spaces)
    user = spaces.service(2)
    with_samples = user.use_template(app["template_id"], {"name": "Samples"})
    bare = user.use_template(app["template_id"], {"name": "Bare", "sample_data": False})

    assert ids(user, with_samples, "courses") == ["c1"]
    assert ids(user, bare, "courses") == [] and ids(user, bare, "lessons") == []
    assert bare["published_revision"]
    with pytest.raises(InvalidInput):
        user.use_template(app["template_id"], {"sample_data": "no"})


def test_a_grant_landing_while_a_template_is_created_removes_the_new_space(
    spaces: Fixture,
) -> None:
    from omnigent.spaces import service as service_module

    owner = spaces.service(1)
    real = service_module.SpaceService._save_settings

    def grant_first(self, space, **changes):  # type: ignore[no-untyped-def]
        # An ordinary grant lands in the window before the template mode is saved.
        if changes.get("mode") == "template":
            spaces.access.share({"id": space.id}, 2, READ)
        return real(self, space, **changes)

    service_module.SpaceService._save_settings = grant_first  # type: ignore[method-assign]
    try:
        with pytest.raises(Conflict) as refused:
            owner.create("Synthetic course", as_template=True)
    finally:
        service_module.SpaceService._save_settings = real  # type: ignore[method-assign]

    assert refused.value.reason == "busy"
    assert owner.list_owned()["items"] == []
    assert spaces.access.grants == {}


def test_a_failed_grant_check_removes_the_new_template_and_its_grants(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.spaces import service as service_module

    owner = spaces.service(1)
    real = service_module.SpaceService._save_settings

    def grant_then_save(self, space, **changes):  # type: ignore[no-untyped-def]
        if changes.get("mode") == "template":
            spaces.access.share({"id": space.id}, 2, READ)
        return real(self, space, **changes)

    def unreadable(space_id: str, mode: str) -> bool:
        raise OSError("grants unreadable")

    monkeypatch.setattr(service_module.SpaceService, "_save_settings", grant_then_save)
    monkeypatch.setattr(spaces.access, "has_grants_outside_mode", unreadable)

    with pytest.raises(OSError):
        owner.create("Synthetic course", as_template=True)
    assert owner.list_owned()["items"] == []
    assert spaces.access.grants == {}


def test_a_template_reports_the_viewers_newest_unpublished_draft(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = owner.create("Synthetic course", as_template=True)
    assert owner.get(app["id"])["pending_revision_id"] is None
    first = revision(owner, app)
    assert owner.get(app["id"])["pending_revision_id"] == first["id"]
    published = owner.publish(app["id"], {"revision_id": first["id"], "if_version": None})
    assert published["pending_revision_id"] is None
    second = revision(owner, app, html="<main>v2</main>")
    assert owner.get(app["id"])["pending_revision_id"] == second["id"]
    # Publish the newer one, then republish the older: the newer stays published, not pending.
    newer = owner.publish(
        app["id"], {"revision_id": second["id"], "if_version": published["version"]}
    )
    assert newer["pending_revision_id"] is None
    rolled_back = owner.publish(
        app["id"], {"revision_id": first["id"], "if_version": newer["version"]}
    )
    assert rolled_back["published_revision"] == first["id"]
    assert rolled_back["pending_revision_id"] is None
    assert owner.get(app["id"])["pending_revision_id"] is None
    # Only someone who may publish is told; a viewer is not.
    spaces.access.share(app, 2, READ)
    assert spaces.service(2).get(app["id"])["pending_revision_id"] is None


def test_a_pending_draft_write_that_loses_to_another_upload_is_retried(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.spaces.documents import ImmutableDocumentStore

    owner = spaces.service(1)
    app = owner.create("Synthetic course", as_template=True)
    real_create, real_replace = ImmutableDocumentStore.create, ImmutableDocumentStore.replace
    lost = {"create": 1, "replace": 1}

    def lose_once(name, real):  # type: ignore[no-untyped-def]
        def wrapped(self, collection, *args, **kwargs):  # type: ignore[no-untyped-def]
            # Another upload of the viewer's wrote the pending document first, once.
            if collection == "pending" and lost[name]:
                lost[name] -= 1
                raise Conflict("pending changed", reason="version_mismatch")
            return real(self, collection, *args, **kwargs)

        return wrapped

    monkeypatch.setattr(ImmutableDocumentStore, "create", lose_once("create", real_create))
    monkeypatch.setattr(ImmutableDocumentStore, "replace", lose_once("replace", real_replace))
    first = revision(owner, app)  # The pending document is created after one lost write.
    assert owner.get(app["id"])["pending_revision_id"] == first["id"]
    second = revision(owner, app, html="<main>v2</main>")  # Replaced after one lost write.
    assert owner.get(app["id"])["pending_revision_id"] == second["id"]


def test_an_ordinary_space_keeps_no_pending_draft(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.spaces.documents import ImmutableDocumentStore

    owner = spaces.service(1)
    app = owner.create("Synthetic board")
    writes: list[str] = []
    real_create = ImmutableDocumentStore.create

    def spy(self, collection, *args, **kwargs):  # type: ignore[no-untyped-def]
        writes.append(collection)
        return real_create(self, collection, *args, **kwargs)

    monkeypatch.setattr(ImmutableDocumentStore, "create", spy)
    first = revision(owner, app)
    second = revision(owner, app, html="<main>v2</main>")
    assert "pending" not in writes
    assert owner.get(app["id"])["pending_revision_id"] is None
    assert first["id"] != second["id"]


def test_a_template_page_carries_its_page_and_defaults_and_nothing_else(spaces: Fixture) -> None:
    app = publish_template(spaces)
    # A newer draft, with other page and defaults, must not show on the template's page.
    revision(spaces.service(1), app, defaults={}, html="<main>private draft</main>")
    page = spaces.service(2).template(app["template_id"])
    assert set(page) == {
        "template_id",
        "name",
        "owner_id",
        "owner_email",
        "browse_url",
        "revision",
    }
    assert page["revision"]["html"] == "<main>v1</main>"
    assert page["revision"]["sdk_version"] == 1
    assert page["revision"]["collection_defaults"] == DEFAULTS


def test_a_viewers_templates_page_through_their_own_and_then_the_shared_ones(
    spaces: Fixture,
) -> None:
    shared = publish_template(spaces)  # Its owner's, shared with person 2 as a template.
    user = spaces.service(2)
    for number in range(2):
        made = user.create(f"Mine {number}", as_template=True)
        created = revision(user, made)
        user.publish(made["id"], {"revision_id": created["id"], "if_version": None})

    # Ordinary and unpublished spaces come before the published ones in the owner's index.
    user.create("Plain board")
    user.create("Unpublished course", as_template=True)
    seen: list[tuple[str, str]] = []
    cursor = None
    for _ in range(10):
        page = user.templates(limit=1, cursor=cursor)
        assert len(page["items"]) <= 1
        seen += [(item["name"], item["shared_via"]) for item in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert cursor is None
    # The viewer's own first, in their index order, then the shared one.
    assert [via for _, via in seen] == ["owner", "owner", "user"], shared["template_id"]
    assert sorted(name for name, _ in seen) == [
        "Mine 0",
        "Mine 1",
        "Synthetic course",
    ]


def test_owners_list_their_own_published_templates(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish_template(spaces)
    owner.create("Unpublished course", as_template=True)
    owner.create("Synthetic board")

    listed = owner.templates()["items"]
    assert [(item["template_id"], item["shared_via"]) for item in listed] == [
        (app["template_id"], "owner")
    ]
    assert listed[0]["name"] == "Synthetic course" and listed[0]["owner_id"] == person(1)


def test_a_space_mode_space_is_no_template(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = owner.create("Synthetic board")
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})
    spaces.access.share(app, 2, TEMPLATE_ONLY)
    with pytest.raises(NotFound):
        spaces.service(2).template(app["template_id"])


def test_drafts_stay_in_the_uploaders_own_folder_until_published(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = owner.create("Synthetic board")
    created = revision(owner, app)
    mine = [
        path
        for path in spaces.user_folder(person(1), app)
        if f"/drafts/{created['id']}.json" in path
    ]
    assert len(mine) == 1
    assert not [
        path
        for path in spaces.snapshot()
        if path.startswith(f"spaces/{app['id']}/") and path.endswith(f"/{created['id']}.json")
    ]

    owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})

    handle = spaces.store.space_files(app["id"])
    assert handle.read_json(f"code/revisions/{created['id']}.json")
    draft = revision(owner, app, html="<main>v2</main>")
    assert not [
        path
        for path in spaces.snapshot()
        if path.startswith(f"spaces/{app['id']}/") and path.endswith(f"/{draft['id']}.json")
    ]


def test_the_name_lives_in_the_settings_from_create(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = owner.create("First name", as_template=True)
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})
    assert owner.template(app["template_id"])["name"] == "First name"
    owner.rename(app["id"], {"name": "Second name"})
    assert owner.template(app["template_id"])["name"] == "Second name"


def test_opened_template_links_feed_shared_templates_where_shares_cant_be_listed(
    spaces: Fixture,
) -> None:
    from tests.spaces.test_space_opened import UnlistedAccess

    access = UnlistedAccess(spaces.store)
    access.grants = spaces.access.grants
    spaces.access = access
    app = publish_template(spaces)
    user = spaces.service(2)
    assert user.templates()["items"] == []

    user.template(app["template_id"])

    listed = user.templates()["items"]
    assert [item["template_id"] for item in listed] == [app["template_id"]]
    assert listed[0]["shared_via"] == "opened"
    spaces.access.forget(app["id"])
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
def test_defaults_must_fit_the_revision(spaces: Fixture, defaults: dict, match: str) -> None:
    owner = spaces.service(1)
    app = owner.create("Synthetic course")
    with pytest.raises(InvalidInput, match=match):
        revision(owner, app, defaults=defaults)


def test_defaults_are_bounded(spaces: Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.spaces import service as service_module

    monkeypatch.setattr(service_module, "MAX_DEFAULT_RECORDS", 1)
    owner = spaces.service(1)
    with pytest.raises(CapacityExceeded):
        revision(owner, owner.create("Synthetic course"))


def test_default_unique_values_compare_as_live_records_do(spaces: Fixture) -> None:
    owner = spaces.service(1)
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


def test_a_malformed_default_reference_is_invalid_input_not_an_error(spaces: Fixture) -> None:
    owner = spaces.service(1)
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
    spaces: Fixture, derived: bool
) -> None:
    owner = spaces.service(1)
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
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.spaces import service as service_module
    from tests.spaces.test_space_opened import UnlistedAccess

    access = UnlistedAccess(spaces.store)
    access.grants = spaces.access.grants
    spaces.access = access
    kept, revoked = publish_template(spaces), publish_template(spaces)
    user = spaces.service(2)
    user.template(kept["template_id"])
    user.template(revoked["template_id"])
    spaces.access.forget(revoked["id"])

    def full_disk(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(service_module.SpaceService, "_save_shelf", full_disk)
    # Recording fails quietly, and so does pruning, which still leaves the revoked one out.
    assert user.template(kept["template_id"])["template_id"] == kept["template_id"]
    assert [item["template_id"] for item in user.templates()["items"]] == [kept["template_id"]]


def test_a_publish_whose_copy_fails_changes_nothing_for_template_users(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Publishing copies the revision into code/ before naming it, so a copy that fails (a
    full disk) leaves the template on its previous revision, listed and usable."""
    from omnigent.spaces import service as service_module
    from tests.spaces.test_space_opened import UnlistedAccess

    access = UnlistedAccess(spaces.store)
    access.grants = spaces.access.grants
    spaces.access = access
    app = publish_template(spaces)
    owner, user = spaces.service(1), spaces.service(2)
    user.template(app["template_id"])
    newer = revision(owner, app, html="<main>v2</main>")

    def full_disk(*args):  # type: ignore[no-untyped-def]
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(service_module.SpaceService, "_promote_draft", full_disk)
    with pytest.raises(OSError):
        owner.publish(app["id"], {"revision_id": newer["id"], "if_version": app["version"]})

    assert owner.get(app["id"])["published_revision"] == app["published_revision"]
    assert [item["template_id"] for item in user.templates()["items"]] == [app["template_id"]]
    assert user.template(app["template_id"])["revision"]["id"] == app["published_revision"]


def test_a_publish_whose_lock_copy_fails_raises_and_a_retry_publishes(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock failure during the copy of the revision is busy, not a collision:
    the publish fails instead of acknowledging a copy that never happened, the
    template users keep the previous revision, and a retry publishes."""
    pytest.importorskip("databricks.sdk")
    from omnigent.stores.space_store import Busy
    from omnigent.stores.space_store.databricks_volume import (
        _PATH_NS,
        DatabricksVolumeSpaceStore,
        _lock_material,
    )
    from tests.spaces.conftest import StoreLayout
    from tests.spaces.test_space_opened import UnlistedAccess
    from tests.stores.fake_databricks_files import (
        VOLUME_URI,
        FakeDatabricksFiles,
        FakeWorkspaceClient,
        InProcessLocks,
    )

    files, locks = FakeDatabricksFiles(), InProcessLocks()
    store = DatabricksVolumeSpaceStore(
        VOLUME_URI, lock_coordinator=locks, workspace_client=FakeWorkspaceClient(files)
    )
    spaces = Fixture(store, StoreLayout(fake=files, locks=locks))
    request.addfinalizer(spaces.close)
    access = UnlistedAccess(store)
    access.grants = spaces.access.grants
    spaces.access = access
    app = publish_template(spaces)
    owner, user = spaces.service(1), spaces.service(2)
    user.template(app["template_id"])
    newer = revision(owner, app, html="<main>v2</main>")

    # The lock service fails once, on the copy's own lock request.
    copied = _lock_material(store._root, _PATH_NS, f"spaces/{app['id']}/files", "code/revisions")
    failed = {"once": False}
    real_open = locks.open_lease

    def failing_open(query_name: str):  # type: ignore[no-untyped-def]
        lease = real_open(query_name)
        real_acquire = lease.acquire

        def acquire(requests, **kwargs):  # type: ignore[no-untyped-def]
            if not failed["once"] and any(key == copied for key, _ in requests):
                failed["once"] = True
                raise RuntimeError("the lock service failed once")
            return real_acquire(requests, **kwargs)

        lease.acquire = acquire  # type: ignore[method-assign]
        return lease

    with monkeypatch.context() as patch:
        patch.setattr(locks, "open_lease", failing_open)
        with pytest.raises(Busy):
            owner.publish(app["id"], {"revision_id": newer["id"], "if_version": app["version"]})
    assert failed["once"], "the copy's lock request failed"
    assert owner.get(app["id"])["published_revision"] == app["published_revision"]
    assert user.template(app["template_id"])["revision"]["id"] == app["published_revision"]
    owner.publish(app["id"], {"revision_id": newer["id"], "if_version": app["version"]})
    assert user.template(app["template_id"])["revision"]["id"] == newer["id"]


def test_a_publish_that_fails_after_its_copy_keeps_the_draft_pending(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy is made before the publication is written: when the write then fails, the
    publication is unchanged and the draft the copy came from is still pending."""
    from omnigent.spaces.documents import ImmutableDocumentStore

    owner = spaces.service(1)
    app = owner.create("Synthetic course", as_template=True)
    first = revision(owner, app)
    published = owner.publish(app["id"], {"revision_id": first["id"], "if_version": None})
    newer = revision(owner, app, html="<main>v2</main>")
    assert owner.get(app["id"])["pending_revision_id"] == newer["id"]

    def failing_write(self, collection, *args, **kwargs):  # type: ignore[no-untyped-def]
        if collection == "publication":
            raise OSError(5, "Input/output error")
        return real_write(self, collection, *args, **kwargs)

    real_write = ImmutableDocumentStore.replace
    monkeypatch.setattr(ImmutableDocumentStore, "replace", failing_write)
    with pytest.raises(OSError):
        owner.publish(app["id"], {"revision_id": newer["id"], "if_version": published["version"]})
    monkeypatch.undo()

    current = owner.get(app["id"])
    assert current["published_revision"] == first["id"]
    assert current["pending_revision_id"] == newer["id"]


def test_a_publish_before_or_after_a_template_is_created_leaves_no_agent_published_template(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A space is discoverable before its template mode is saved. An agent that publishes in
    that window (the space still reads as a space) must not leave a template it published: the
    new space is removed instead, and an agent's publish after the mode is saved is refused."""
    from omnigent.spaces import service as service_module

    owner = spaces.service(1)
    real_make = service_module.SpaceService._make_template
    published_meanwhile: list[str] = []

    def agent_publishes_first(self, space):  # type: ignore[no-untyped-def]
        # The window: the space exists, its mode isn't saved yet.
        created = self.create_revision(
            space.id, {"html": "<main/>", "sdk_version": 1, "capabilities": []}
        )
        published = self.publish(
            space.id, {"revision_id": created["id"], "if_version": None}, from_agent=True
        )
        published_meanwhile.append(published["published_revision"])
        return real_make(self, space)

    monkeypatch.setattr(service_module.SpaceService, "_make_template", agent_publishes_first)
    with pytest.raises(Conflict) as refused:
        owner.create("Synthetic course", as_template=True)
    assert refused.value.reason == "busy" and published_meanwhile
    assert owner.list_owned()["items"] == []

    monkeypatch.undo()
    app = owner.create("Synthetic course", as_template=True)
    created = revision(owner, app)
    with pytest.raises(SpaceError) as after:
        owner.publish(
            app["id"], {"revision_id": created["id"], "if_version": None}, from_agent=True
        )
    assert after.value.status == 403


def test_a_publication_keeps_a_bounded_history_and_publishing_keeps_working(
    spaces: Fixture,
) -> None:
    """The publication document has a size limit, so its list of published revisions is bounded;
    publishing many distinct revisions still works."""
    from omnigent.spaces import service as service_module

    owner = spaces.service(1)
    app = owner.create("Synthetic course", as_template=True)
    version = None
    count = service_module.MAX_PUBLISHED_REVISIONS + 3
    for number in range(count):
        draft = revision(owner, app, html=f"<main>{number}</main>")
        version = owner.publish(app["id"], {"revision_id": draft["id"], "if_version": version})[
            "version"
        ]
    history = owner._publication(spaces.store.get(app["id"]))["value"]["published"]
    assert len(history) == service_module.MAX_PUBLISHED_REVISIONS
    assert owner.get(app["id"])["pending_revision_id"] is None


def test_a_publish_that_fails_only_in_clearing_its_pending_draft_still_succeeds(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clearing the pending draft is best effort. When it fails after the publication is
    written, the publish succeeds, and rolling back to an older revision doesn't bring the
    published draft back as pending."""
    from omnigent.spaces.documents import ImmutableDocumentStore

    owner = spaces.service(1)
    app = owner.create("Synthetic course", as_template=True)
    older = revision(owner, app, html="<main>older</main>")
    first = owner.publish(app["id"], {"revision_id": older["id"], "if_version": None})
    draft = revision(owner, app)
    real_replace = ImmutableDocumentStore.replace

    def failing_pending(self, collection, *args, **kwargs):  # type: ignore[no-untyped-def]
        if collection == "pending":
            raise OSError(5, "Input/output error")
        return real_replace(self, collection, *args, **kwargs)

    monkeypatch.setattr(ImmutableDocumentStore, "replace", failing_pending)
    published = owner.publish(
        app["id"], {"revision_id": draft["id"], "if_version": first["version"]}
    )
    monkeypatch.undo()
    assert published["published_revision"] == draft["id"]
    assert owner.get(app["id"])["pending_revision_id"] is None

    # Roll back to the older revision: the draft still names its pending pointer, but it was
    # published, so it stays absent.
    rolled = owner.publish(
        app["id"], {"revision_id": older["id"], "if_version": published["version"]}
    )
    assert rolled["published_revision"] == older["id"]
    assert rolled["pending_revision_id"] is None
    assert owner.get(app["id"])["pending_revision_id"] is None


def test_only_the_owners_own_read_repairs_the_owner_a_template_names(spaces: Fixture) -> None:
    app = publish_template(spaces)
    spaces.access.share(app, 3, EDIT)
    named = _name_another_owner(spaces, app)
    spaces.service(3).get(app["id"])
    assert named() == person(3)
    assert spaces.service(1).get(app["id"])["owner_id"] == person(1)
    assert named() == person(1)


def _name_another_owner(spaces: Fixture, app: dict) -> Callable[[], str]:
    """Make the template's settings name ``person(3)``, as a publisher could write them or a
    move to another owner leaves them; returns a reader of the owner they name."""
    state = ImmutableDocumentStore(spaces.store.space_files(app["id"]), "code/state")
    current = state.get("settings", "current")
    assert current is not None
    state.replace(
        "settings",
        "current",
        {**current.value, "owner_id": person(3)},
        current.version,
        "forged",
        person(3),
    )

    def named() -> str:
        found = state.get("settings", "current")
        assert found is not None
        return found.value["owner_id"]

    return named


def test_listing_templates_repairs_one_whose_settings_name_someone_else(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.space_store.deadline import write_fence

    app = publish_template(spaces)
    named = _name_another_owner(spaces, app)

    # Under a fence admitted for no one space (the owner-side cache's), the listing leaves the
    # repair, a write to the space, to a request admitted for it, as listing spaces does.
    with write_fence(60.0):
        assert spaces.service(1).templates()["items"] == []
    assert named() == person(3)

    opened, _ = record_file_access(monkeypatch, spaces.layout.root, binary_reads_only=True)
    read_at_commit: list[int] = []

    def noting_settings_commits(real):  # type: ignore[no-untyped-def]
        def commit(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
            if "/settings/current/" in posix_path(target):
                read_at_commit.append(len(opened))
            return real(source, target, *args, **kwargs)

        return commit

    monkeypatch.setattr(os, "replace", noting_settings_commits(os.replace))
    monkeypatch.setattr(os, "link", noting_settings_commits(os.link))
    # Not left out of its owner's templates until they open the space: the listing repairs it.
    items = spaces.service(1).templates()["items"]
    assert [(item["template_id"], item["shared_via"]) for item in items] == [
        (app["template_id"], "owner")
    ]
    # Before the repair is written, the listing reads the settings once to see it is due and
    # once under the lock, three files each here; the other four are the store's own.
    read = [
        path for path in opened[: read_at_commit[0]] if "/settings/current/" in posix_path(path)
    ]
    assert len(read) == 10
    assert named() == person(1)


@contextlib.contextmanager
def _failing_repairs(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch, space_id: str, failure: str
) -> Iterator[None]:
    """Inside, a repair of the space's settings can't be made: with ``"write fails"`` the
    filesystem refuses every commit of settings, with ``"lock busy"`` another thread holds
    the space's lifecycle lock, as another request would."""
    import threading

    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with spaces.store.space_files(space_id).exclusive("lifecycle"):
            held.set()
            release.wait(timeout=10)

    def refuse_settings_commit(real):  # type: ignore[no-untyped-def]
        def commit(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
            if "/settings/current/" in posix_path(target):
                raise OSError(5, "Input/output error")
            return real(source, target, *args, **kwargs)

        return commit

    holder = threading.Thread(target=hold)
    with monkeypatch.context() as broken:
        if failure == "write fails":
            broken.setattr(os, "replace", refuse_settings_commit(os.replace))
            broken.setattr(os, "link", refuse_settings_commit(os.link))
        else:
            holder.start()
            assert held.wait(timeout=10)
        try:
            yield
        finally:
            release.set()
            if holder.is_alive():
                holder.join()


@pytest.mark.parametrize("failure", ["write fails", "lock busy"])
def test_a_template_list_whose_owner_repair_fails_is_retried_not_short(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from omnigent.stores.space_store import Busy

    app = publish_template(spaces)
    named = _name_another_owner(spaces, app)
    with _failing_repairs(spaces, monkeypatch, app["id"], failure):
        # A failed page to retry, not one that leaves the owner's template out.
        with pytest.raises(Busy):
            spaces.service(1).templates()
    assert named() == person(3)
    items = spaces.service(1).templates()["items"]
    assert [item["template_id"] for item in items] == [app["template_id"]]
    assert named() == person(1)


def test_a_template_list_that_cant_tell_whether_a_failed_repair_matters_is_retried(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.space_store import Busy

    app = publish_template(spaces)
    named = _name_another_owner(spaces, app)
    real_open = io.open

    def refuse_publication_reads(file, *args, **kwargs):  # type: ignore[no-untyped-def]
        if isinstance(file, (str, os.PathLike)) and "/publication/current/" in posix_path(file):
            raise OSError(5, "Input/output error")
        return real_open(file, *args, **kwargs)

    with _failing_repairs(spaces, monkeypatch, app["id"], "write fails"):
        with monkeypatch.context() as unreadable:
            # Nor can the filesystem read its publication, to tell whether the list needs it.
            unreadable.setattr(io, "open", refuse_publication_reads)
            with pytest.raises(Busy):
                spaces.service(1).templates()
    assert named() == person(3)
    items = spaces.service(1).templates()["items"]
    assert [item["template_id"] for item in items] == [app["template_id"]]


@pytest.mark.parametrize("other", ["published ordinary space", "unpublished template"])
def test_a_failed_repair_of_a_space_not_on_the_list_leaves_the_template_list(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    app = publish_template(spaces)
    owner = spaces.service(1)
    space = owner.create("Synthetic notes", as_template=other == "unpublished template")
    if other == "published ordinary space":
        # Published, so only its mode keeps it off the list.
        owner.publish(
            space["id"], {"revision_id": revision(owner, space)["id"], "if_version": None}
        )
    named = _name_another_owner(spaces, space)
    with _failing_repairs(spaces, monkeypatch, space["id"], "write fails"):
        # It isn't on the list, so its repair can wait and the list doesn't fail for it.
        items = spaces.service(1).templates()["items"]
    assert [item["template_id"] for item in items] == [app["template_id"]]
    assert named() == person(3)


def test_where_usernames_ignore_case_the_owner_under_another_case_repairs_and_uses_it(
    spaces: Fixture,
) -> None:
    from tests.spaces.test_space_opened import UnlistedAccess

    class CaseBlindUnlistedAccess(UnlistedAccess):
        """Usernames that ignore case, and shares that can't be listed, as where access
        comes from folder permissions."""

        def same_user(self, left: str, right: str) -> bool:
            return left.casefold() == right.casefold()

    app = publish_template(spaces)
    named = _name_another_owner(spaces, app)
    access = CaseBlindUnlistedAccess(spaces.store)
    access.grants = spaces.access.grants
    # The deployment's grants give the owner their space under any case.
    spaces.access.grants[person(1).upper(), app["id"]] = FULL_ACCESS
    owner = SpaceService(spaces.store, access, SpaceViewer(person(1).upper()))

    owner.get(app["id"])
    assert named() == person(1)
    # Without the grant, only the owner check can let them use it.
    del spaces.access.grants[person(1).upper(), app["id"]]
    assert owner.template(app["template_id"])["template_id"] == app["template_id"]
    # Their own spaces are found by their exact username, so the link they opened is what
    # keeps the template in their list, and listing doesn't drop it as their own.
    for _ in range(2):
        items = owner.templates()["items"]
        assert [(item["template_id"], item["shared_via"]) for item in items] == [
            (app["template_id"], "opened")
        ]


def test_by_default_usernames_differing_by_case_or_registration_are_someone_else(
    spaces: Fixture,
) -> None:
    app = publish_template(spaces)
    named = _name_another_owner(spaces, app)
    spaces.access.grants[person(1).upper(), app["id"]] = EDIT
    for viewer in (SpaceViewer(person(1).upper()), SpaceViewer(person(1), "registered-again")):
        SpaceService(spaces.store, spaces.access, viewer).get(app["id"])
        assert named() == person(3)


@pytest.mark.parametrize("reason", [(), ("Sharing is off",)])
def test_a_withheld_template_is_hidden_but_its_link_is_kept(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch, reason: tuple[str, ...]
) -> None:
    from tests.spaces.test_space_opened import UnlistedAccess

    access = UnlistedAccess(spaces.store)
    access.grants = spaces.access.grants
    spaces.access = access
    withheld, revoked = publish_template(spaces), publish_template(spaces)
    user = spaces.service(2)
    user.template(withheld["template_id"])
    user.template(revoked["template_id"])
    spaces.access.forget(revoked["id"])

    def withhold(self, viewer_id, template_id, *args):  # type: ignore[no-untyped-def]
        if template_id == withheld["template_id"]:
            raise AccessWithheld(*reason)
        return False

    with monkeypatch.context() as policy:
        policy.setattr(UnlistedAccess, "can_use_template", withhold)
        assert user.templates()["items"] == []
        for refused in (user.template, lambda found: user.use_template(found, {})):
            # The same answer as for one no longer shared, whatever the policy's error says.
            for found in (withheld, revoked):
                with pytest.raises(NotFound) as error:
                    refused(found["template_id"])
                assert str(error.value) == "Template not found"

    links = user._shelf.get("templates", "all").value["items"]
    assert [link["template_id"] for link in links] == [withheld["template_id"]]
    assert [item["template_id"] for item in user.templates()["items"]] == [withheld["template_id"]]


def test_shared_templates_page_without_skipping_when_one_becomes_unavailable(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.spaces import service as service_module
    from tests.spaces.test_space_opened import UnlistedAccess

    access = UnlistedAccess(spaces.store)
    access.grants = spaces.access.grants
    spaces.access = access
    apps = [publish_template(spaces) for _ in range(3)]
    user = spaces.service(2)
    clock = iter(range(1000, 1010))
    monkeypatch.setattr(service_module.time, "time", lambda: next(clock))
    for app in reversed(apps):  # Opened last is listed first: A, B, C.
        user.template(app["template_id"])
    a, b, c = (app["template_id"] for app in apps)

    first = user.templates(limit=1)
    assert [item["template_id"] for item in first["items"]] == [a]
    # A becomes unavailable for a while (a publish finishing).
    real = service_module.SpaceService._template

    def busy_a(self, template_id):  # type: ignore[no-untyped-def]
        if template_id == a:
            raise service_module.Conflict("busy", reason="busy")
        return real(self, template_id)

    monkeypatch.setattr(service_module.SpaceService, "_template", busy_a)
    seen, cursor = [], first["next_cursor"]
    while cursor is not None:
        page = user.templates(limit=1, cursor=cursor)
        seen += [item["template_id"] for item in page["items"]]
        cursor = page["next_cursor"]
    assert seen == [b, c]


@ON_PRODUCTION_HANDLES
def test_a_rename_whose_settings_write_fails_leaves_the_name_where_it_was(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = spaces.service(1)
    app = owner.create("First name", as_template=True)
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})

    def refuse_settings_commit(real):  # type: ignore[no-untyped-def]
        # The settings are written first; the filesystem refuses that commit, so nothing else runs.
        def commit(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
            if "/settings/current/" in posix_path(target) and "Second name" in Path(
                source
            ).read_text(errors="replace"):
                raise OSError("synthetic failure at the filesystem commit of the settings")
            return real(source, target, *args, **kwargs)

        return commit

    monkeypatch.setattr(os, "replace", refuse_settings_commit(os.replace))
    monkeypatch.setattr(os, "link", refuse_settings_commit(os.link))
    with pytest.raises(OSError):
        owner.rename(app["id"], {"name": "Second name"})

    # The settings are written first, so a refused rename changes no metadata.
    assert owner.get(app["id"])["name"] == "First name"
    assert owner.template(app["template_id"])["name"] == "First name"


@ON_PRODUCTION_HANDLES
def test_a_rename_whose_metadata_write_fails_after_its_settings_is_repaired_on_the_next_read(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The settings name ran ahead of the metadata; the next read brings the settings back in line
    # with the metadata, so the rename is undone and the template follows. A retry then succeeds.
    owner = spaces.service(1)
    app = owner.create("First name", as_template=True)
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})
    real_replace = os.replace
    armed = {"on": True}

    def failing_metadata_commit(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
        # The settings are saved first; the metadata commit then fails at the filesystem.
        if armed["on"] and posix_path(target).endswith("/space.json"):
            armed["on"] = False
            raise OSError("synthetic failure committing the metadata after the settings")
        return real_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", failing_metadata_commit)
    with pytest.raises(OSError):
        owner.rename(app["id"], {"name": "Second name"})
    assert armed["on"] is False

    # The next read repairs the settings to the metadata's name, and the template follows.
    assert owner.get(app["id"])["name"] == "First name"
    assert owner.template(app["template_id"])["name"] == "First name"
    assert owner.rename(app["id"], {"name": "Second name"})["name"] == "Second name"
    assert owner.template(app["template_id"])["name"] == "Second name"


def test_a_rename_waits_out_another_change_holding_the_space(spaces: Fixture) -> None:
    import threading

    owner = spaces.service(1)
    app = owner.create("First name")
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with spaces.store.space_files(app["id"]).exclusive("lifecycle"):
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


def test_template_reads_lock_what_full_scope_writers_lock(spaces: Fixture) -> None:
    from omnigent.stores.space_store import PrefixedFiles

    names: list[str] = []
    files = spaces.store.space_files(spaces.service(1).create("Board")["id"])
    real = files.exclusive

    def exclusive(name: str):  # type: ignore[no-untyped-def]
        names.append(name)
        return real(name)

    files.exclusive = exclusive  # type: ignore[method-assign]
    with PrefixedFiles(files, "code").exclusive("state/settings"):
        pass
    assert names == ["code/state/settings"]


def test_a_stale_read_never_undoes_a_finished_rename(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = owner.create("First name", as_template=True)
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})
    stale = spaces.store.get(app["id"])  # Read with the first name.
    owner.rename(app["id"], {"name": "Second name"})

    # A read that resolved the space before the rename repairs nothing back.
    owner._reconciled_settings(stale)

    assert owner.template(app["template_id"])["name"] == "Second name"


def test_an_owner_opening_their_own_link_doesnt_list_it_as_shared(spaces: Fixture) -> None:
    from tests.spaces.test_space_opened import UnlistedAccess

    access = UnlistedAccess(spaces.store)
    spaces.access = access
    owner = spaces.service(1)
    app = owner.create("Mine")
    created = revision(owner, app)
    app = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})

    owner.template(app["template_id"])

    assert owner.templates()["items"] == []
    assert owner._shelf.get("templates", "all") is None


def test_a_copy_of_a_copy_keeps_the_original_template(spaces: Fixture) -> None:
    app = publish_template(spaces)
    first = spaces.service(2).use_template(app["template_id"], {})
    # What the template was when it was used, whatever happens to it afterwards.
    original = {
        "template_id": app["template_id"],
        "revision_id": app["published_revision"],
        "template_name": "Synthetic course",
        "publisher": person(1),
        "publisher_name": "Ada Lovelace",
    }
    spaces.service(1).rename(app["id"], {"name": "Renamed course"})
    spaces.service(1).delete(app["id"])
    second = spaces.service(2).copy(first["id"], {})
    spaces.access.share(second, 3, READ)

    assert named(spaces, 2).get(first["id"])["origin"] == original
    assert named(spaces, 3).get(second["id"])["origin"] == original


def test_a_space_made_before_origins_named_their_template_still_opens(spaces: Fixture) -> None:
    from omnigent.spaces.documents import ImmutableDocumentStore

    app = publish_template(spaces)
    made = spaces.service(2).use_template(app["template_id"], {})
    # Rewrites the record as an earlier release wrote it: the two IDs only.
    state = ImmutableDocumentStore(spaces.store.space_files(made["id"]), "code/state")
    current = state.get("template", "source")
    assert current is not None
    state.replace(
        "template",
        "source",
        {"template_id": app["template_id"], "revision_id": app["published_revision"]},
        current.version,
        "older-release",
        person(2),
    )

    origin = spaces.service(2).get(made["id"])["origin"]
    assert origin["template_id"] == app["template_id"]
    assert origin["template_name"] is None and origin["publisher"] is None
    assert spaces.service(2).copy(made["id"], {})["name"].startswith("Copy of")


@pytest.mark.parametrize(
    "damaged",
    [
        b"{not json",
        # Readable records, each otherwise intact: one whose template ID isn't a string, and
        # ones whose name or publisher is there but not a string, which a copy would otherwise
        # keep as missing.
        {"template_id": 7},
        {"template_name": ["Synthetic course"]},
        {"publisher": 7},
    ],
    ids=["unreadable", "template-not-text", "name-not-text", "publisher-not-text"],
)
def test_a_space_with_a_damaged_origin_opens_but_is_not_copied(
    spaces: Fixture, damaged: bytes | dict
) -> None:
    """Damage can't be used to copy a space without saying where it came from."""
    app = publish_template(spaces)
    user = spaces.service(2)
    made = user.use_template(app["template_id"], {})
    if isinstance(damaged, dict):
        from omnigent.spaces.documents import ImmutableDocumentStore

        state = ImmutableDocumentStore(spaces.store.space_files(made["id"]), "code/state")
        current = state.get("template", "source")
        assert current is not None
        value = {**current.value, **damaged}
        assert isinstance(value.get("revision_id"), str)
        state.replace("template", "source", value, current.version, "damage", person(2))
    else:
        # Damage the stored file itself, below the service.
        sources = [
            name
            for name in spaces.snapshot()
            if made["id"] in name and "template" in name and "source" in name
        ]
        assert sources, "the stored origin was not found"
        for name in sources:
            spaces.write_bytes(name, damaged)
    before = [item["id"] for item in user.list_owned()["items"]]

    if isinstance(damaged, dict) and "template_id" not in damaged:
        # Opening reads the damaged field as missing and keeps the rest.
        (field,) = damaged
        origin = user.get(made["id"])["origin"]
        assert origin["template_id"] == app["template_id"] and origin[field] is None
        assert user.describe(made["id"])["origin"] == origin
    else:
        assert user.get(made["id"])["origin"] is None
        assert user.describe(made["id"])["origin"] is None
    with pytest.raises(CorruptData):
        user.copy(made["id"], {})
    assert [item["id"] for item in user.list_owned()["items"]] == before


def test_a_copy_waits_for_an_origin_that_cannot_be_read_right_now(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy made without its origin would never get it back, so a passing storage failure
    fails the copy; the space itself still opens."""
    app = publish_template(spaces)
    user = spaces.service(2)
    made = user.use_template(app["template_id"], {})
    before = [item["id"] for item in user.list_owned()["items"]]
    real = Path.open

    def failing(self: Path, *args, **kwargs):  # type: ignore[no-untyped-def]
        if "template/source" in self.as_posix():
            raise OSError("storage is briefly unavailable")
        return real(self, *args, **kwargs)

    with monkeypatch.context() as broken:
        broken.setattr(Path, "open", failing)
        assert user.get(made["id"])["origin"] is None
        with pytest.raises(OSError, match="briefly unavailable"):
            user.copy(made["id"], {})
    assert [item["id"] for item in user.list_owned()["items"]] == before
    copy = user.copy(made["id"], {})
    assert user.get(copy["id"])["origin"]["template_id"] == app["template_id"]
