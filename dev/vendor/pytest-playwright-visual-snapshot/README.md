# Visual snapshot plugin source patch

This test-only package preserves pytest-playwright-visual-snapshot 0.5.1's
fixtures, command-line options, baseline naming, masks and failure artifacts.
It is selected by the root project's editable `tool.uv.sources` entry and is
not included in the published Omnigent package.

The upstream package initializer configures logging through structlog-config,
which requires orjson. The snapshot implementation itself uses only standard
library logging. This copy omits that initializer and its logging dependency;
it does not disable any snapshot comparison or vulnerability check.

The plugin source is from the published 0.5.1 wheel (SHA256
`8487b7d88cd834bb1073a276a6cccadde856080e3da3a5da2a9ccea12a77c45a`).
The source distribution has SHA256
`edc46f95ebb408d8b293e2a24ca07664ba4373294f0dd9f9d1170b06703aaf47`.
The upstream package metadata identifies Michael Bianco as its author and
declares the MIT license in its README. See LICENSE for attribution and terms.

Keep `plugin.py` aligned with upstream behavior. The only functional patch is
the empty package initializer; typing and formatting follow repository rules,
and the browser fixture dependency remains explicit for parametrization. Replace this
copy with an upstream release when it can provide these fixtures without the
vulnerable logging dependency. Run the non-browser plugin contract tests and
the snapshot-update workflow test when updating it.

From the repository root:

```sh
uv run --no-sync pytest --reruns 0 -q \
  tests/test_visual_snapshot_plugin.py \
  tests/github/test_ui_snapshot_update_workflow.py
```
