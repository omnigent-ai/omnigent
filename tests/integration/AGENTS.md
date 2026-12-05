# `tests/integration/`

Per-harness journeys. Selection, the `--integration` gate, mock-LLM mode, the
supported harness names, and the autouse mock-queue reset all live in
`tests/integration/conftest.py`. This directory is excluded from the default
pytest run.

## Authoring

- One journey per file so `--dist=loadscope` can parallelize workers.
- Keep each test inside the CI per-test timeout of 180 seconds, and cap turn
  polls at 50 seconds. `tests/dev/test_integration_authoring.py` rejects
  `flaky` and `llm_flaky` markers; a retry hides a real failure.
- Prompts stay imperative. Assertions check a literal marker such as a uuid
  hex, not that some text came back.
- A new harness needs a nightly workflow matrix leg and an entry in
  `_SUPPORTED_HARNESSES`.
- Do not add a per-file mock-queue reset. The autouse fixture already clears
  the shared queues before and after every test.
