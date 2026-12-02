# omnigent-a2ui

Interactive [A2UI](https://a2ui.org) v1.0 surfaces for Omnigent: agents render
forms, choice pickers and status cards inline in a session's transcript with
the `sys_a2ui_render` and `sys_a2ui_delete` tools, and users act on them.

The package is optional. Install it with the `a2ui` extra:

```sh
pip install 'omnigent[a2ui]'
```

A2UI is active only when this package is installed **and** the server's `a2ui`
feature is on (`OMNIGENT_FEATURES=a2ui`). An agent also opts in with
`tool_groups.a2ui: true`; native harnesses that reach Omnigent's tool relay,
such as `claude-native` and `codex-native`, have it on by default.

Core Omnigent keeps what must exist with or without the package: the
`a2ui_surface_mutation` item type, the `a2ui_surfaces` table and its migration,
the API models and the `a2ui` feature flag. Everything else lives here, and
core reaches it only through `omnigent_a2ui.integration`, via
`omnigent/a2ui_integration.py`.

## Layout

- `protocol.py`: pure validation of A2UI batches against the
  `urn:omnigent:a2ui:catalog:basic-subset:v1` catalog.
- `catalog_schema.py` and `schemas/`: each component's props checked against
  `basic_catalog_v1.json` and `common_types_v1.json`, byte-for-byte copies of
  `@a2ui/web_core` 0.16.1's `src/v1_0/schemas/catalogs/basic/catalog.json` and
  `src/v1_0/schemas/common_types.json`, the definitions the web renderer
  validates against. Their sha256 digests are pinned in
  `tests/test_a2ui_protocol.py`; upgrade them only with web_core.
- `service.py`: accepts batches in two idempotent steps (registry, then
  transcript item) and lists open surfaces.
- `stores/surface_store.py`: the surface registry.
- `server/routes.py`: the `/v1/sessions/{id}/a2ui` routes.
- `tools.py` and `runner.py`: the agent tools and their runner proxy.
- `skills/a2ui/SKILL.md`: the agent-facing `a2ui` skill.

## Tests

```sh
uv run --no-sync pytest integrations/a2ui/tests -q
```
