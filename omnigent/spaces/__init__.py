"""Spaces: small web apps agents build for people, kept beside their sessions.

* :mod:`~omnigent.spaces.service` — one viewer's operations, used by the
  ``/v1/spaces`` routes (:mod:`omnigent.server.spaces`).
* :mod:`~omnigent.spaces.access` — :class:`SpaceAccess`, who may do what.
* :mod:`~omnigent.spaces.documents` — revisioned records on create-only files.
* :mod:`~omnigent.spaces.constraints` — guides and cross-record rules.
* :mod:`~omnigent.spaces.actions` — declared actions and the action ledger.
* :mod:`~omnigent.spaces.progress` — action progress from session state.

Storage is a :class:`~omnigent.stores.space_store.SpaceStore`. See
``designs/SPACES.md``.
"""
