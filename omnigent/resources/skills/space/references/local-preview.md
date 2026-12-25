# Preview a space locally before publishing

`scripts/preview.py` (beside this skill's `SKILL.md`) renders a revision's HTML the way the app
renders it, in headless Chromium, and checks it. Use it before `sys_space_publish`, and whenever a
space's page changes. It needs no server and sends no requests of its own. It limits what a space
can reach in three ways: the host document carries the app's parent policy (`frame-src 'none'`),
which stops the space from navigating its frame; the frame's Content Security Policy blocks its
network requests (`connect-src 'none'`); and the driver's request guard aborts, and records, every
request that is not local. Together these cover HTTP(S) and fetch-style traffic and navigation. They
do not cover WebRTC or UDP: request interception does not see them, and the runtime only removes the
WebRTC constructors on a best-effort basis. Records live in memory.

## What it proves, and what it does not

It proves that the page:

- runs in the frame's sandbox (`allow-scripts` only, an opaque origin) under the frame's Content
  Security Policy, with the design kit's stylesheet and the real `window.omnigent` SDK runtime
  (`sdk_runtime.js`, generated from the app source when the package is built);
- makes SDK calls that succeed or fail as the page expects, against seeded records, actions and
  watches (cached first read, pending, failed, retried, empty);
- renders in light and dark at the widths you pick, without horizontal overflow or console errors;
- cannot `fetch`, use `localStorage`, or report script or CSP errors (the driver checks these).

It does not prove:

- the real server's behaviour: record schemas and constraints, permission rules beyond the seed's
  flags, session and ticket data, or what a real agent session does with an action;
- the app's real colours and fonts. `scripts/palette.json` holds synthetic values in both schemes,
  so contrast and tone are approximate. The host sends the real tokens when the space runs;
- real latency. `--latency-ms` and `host` steps simulate it.

Run the driver where it is, `scripts/preview.py` in this skill's directory. An agent with a shell
does this and never reads the files in `scripts/` into context: `sdk_runtime.js` alone is about
85 KB. Three files are generated, not hand-written: `sdk_runtime.js`, `design_kit.css` and
`frame_contract.json`. An installed wheel contains them. A checkout does not, so the driver renders
them in memory from `web/src/spaces` on each run and writes nothing into the tree. If neither is
possible, the driver exits with a message that this install has no preview assets.

An agent without a shell cannot run the driver. It can read the hand-written files with
`read_skill_file` (`scripts/preview.py`, `scripts/preview_assets.py`, `scripts/fake_host.js`,
`scripts/palette.json`, the example seed and steps), write them unchanged into one scratch
directory, and run `python3 preview.py` there. Without the generated files it cannot run, because
the driver needs them and they are only present in an installed wheel. Paths below are relative to
the skill's directory.

## Requirements

- Python 3.9 or newer.
- Python Playwright and a Chromium build. Install them yourself, and nothing is installed for you:
  `python3 -m pip install playwright` then `python3 -m playwright install chromium`.
  To use an installed Chrome instead, pass `--browser /path/to/chrome`.

Without these, the driver exits with status 2 and prints this same install hint.

## Run it

Write the revision's HTML to a file first (outside the skill directory), then:

```sh
python3 scripts/preview.py PAGE.html --seed SEED.json --steps STEPS.json --out OUT_DIR
```

Options:

| Option | Default | Meaning |
| --- | --- | --- |
| `--seed` | empty | JSON seed (below) |
| `--steps` | none | JSON list of steps (below), run in each rendering |
| `--out` | `space-preview` | PNGs and `report.json` go here |
| `--scheme` | `light,dark` | renderings to make |
| `--width` | `1440` | comma-separated viewport widths; `390` is a phone; an empty list exits 2 |
| `--height` | `900` | viewport height |
| `--latency-ms` | `0` | delay every host answer |
| `--fail METHOD:CODE[:COUNT]` | none | fail the next COUNT (at least 1) calls of METHOD (repeatable) |
| `--read-only` | off | the viewer may not change records |
| `--browser PATH` | bundled | use this Chrome or Chromium executable |
| `--allow-console-errors` | off | do not fail on console errors |
| `--skip-sandbox-check` | off | skip the fetch, storage and origin probe |

Exit status is 0 only when every check passes. `report.json` lists each check, the calls the page
made, the navigations it requested, the records at the end, the frame's error reports and the
horizontal overflow in pixels. Show the person the PNGs, for example the light and dark
`<scheme>-<width>.png` files, and say what the report flagged.

The example, which runs on synthetic data and checks the add, summarize and watch flows:

```sh
python3 scripts/preview.py references/example-page.html \
  --seed scripts/example-seed.json --steps scripts/example-steps.json --out OUT_DIR
```

## Seed

A JSON object. Every field is optional; defaults in brackets.

- `viewer`: `{"id", "displayName"}` [`viewer-preview`]. Authors of new records get this ID.
- `app`: `{"id", "name"}` [`preview-app`].
- `capabilities`: the capabilities the revision holds, from `data.read`, `data.write`,
  `sessions.read`, `tickets.read` [`data.read`, `data.write`].
- `permissions`: `{"writeData", "writeOwnData", "publish"}` [`writeData` true, `publish` false].
  `writeData` lets the page change records. `publish` is the editor's access; the SDK enables action
  controls only when it is true (`Running actions needs Can edit access`).
- `collections`: `{"name": [{"id", "value"}, ...]}`. Each record gets a version and `seed` as author.
  Values are not checked against the revision's schema, so validate them yourself.
- `actions`: `{"name": {"outcome", "summary", "delayMs"}}`. The revision's declared actions. An
  action not listed here is refused, as the real host does. `outcome` is `done` (default), `failed`,
  or `hang` (never finishes, for checking a spinner that stays on). `delayMs` defaults to 1200.
- `cachedCollections`: names whose records the page's first watch read finds already cached (the
  `cached: true` snapshot). Use it to check that the page shows that snapshot at once and then
  replaces it. A plain name caches the default page (100 records). To cache a watch that asks for
  another limit, give `{"collection": "...", "limit": N}`; the SDK serves a cached read only to a
  watch with the same limit.
- `tickets`: `{"stages": [{"id", "name", "outcome"}], "items": [...]}`. By default it makes tickets
  available; `client.tickets.canRead` also needs `tickets.read` in the seed's `capabilities` (and the published
  revision needs that capability too). Each item has `stageId`, `title` and optionally `id`, `number`, `needsInput`,
  `assignee` (`{"id", "name"}`), `ownedByViewer` and `updatedAgoSeconds` (age, so the page's
  "2 h ago" stays stable) and `createdAgoSeconds` (creation order; seed order stands in for it).
  Counts and pages come from the items, newest created first like the server, at most 50 a page. Also
  `ticketsAvailable` (defaults to true when `tickets` is present), `ticketProjectsAvailable`,
  `ticketConsent: "denied"` (reads fail `PERMISSION_DENIED`) and `hidden: true` (the space starts off
  screen).
- `sessions`, `pendingInput`: arrays the session calls return. Shapes as in `sdk.md`.

For example, a seed for a ticket-reading page can contain the following. Include any other
capabilities the page needs too: this list replaces the defaults.

```json
{
  "capabilities": ["tickets.read"],
  "tickets": {
    "stages": [{"id": "open", "name": "Open"}],
    "items": [{"stageId": "open", "title": "Sample task"}]
  }
}
```

Use made-up values only: never the person's real records, and never anything copied from a
published space. The preview is for checking the page, not for data.

## Steps

A JSON list, run in order in each rendering. Each step is one key:

- `{"click": "#selector"}`, `{"fill": {"selector", "text"}}`, `{"press": {"selector", "key"}}`
- `{"wait_ms": 500}`
- `{"expect_text": {"selector", "contains", "timeout_ms"?}}`: passes as soon as the element's text
  contains the value, rechecked every second until `timeout_ms` (default 6000). A transient state
  such as "Pending" passes even when a later state replaces it.
- `{"expect_count": {"selector", "min"?, "max"?}}`
- `{"expect_enabled": {"selector", "enabled": true|false}}`: fails when the control does not exist,
  so a missing button never passes a disabled-state check.
- `{"screenshot": "name"}`: saves `<scheme>-<width>-<name>.png`. The name is a plain word: letters,
  digits, `_` and `-`, up to 64 characters, so the file stays in `--out`.
- `{"evaluate": "() => ..."}`: its value goes to the report.
- `{"theme": "dark"}`: switches the rendering's colour scheme in the frame.
- `{"host": {...}}`: changes the stand-in host for later calls. Keys:
  - `latencyMs`: delay each answer (pending states);
  - `hold: true`, then later `release: true`: holds answers (in-flight states), and `release`
    delivers the held ones and resumes normal replies, so later requests are answered at once. To
    deliver the held answers but keep holding later ones, use `release: "keep-holding"`;
  - `failures`: `[{"method", "code", "count", "message"?, "appliedButLost"?}]`. `count` is at least 1;
    zero or a negative count is an error, not one failure. Codes are the SDK's
    (`UNAVAILABLE`, `DEADLINE_EXCEEDED`, `CONFLICT`, `CONSTRAINT_VIOLATION`, ...). `appliedButLost`
    applies the write and then fails the answer with `mayHaveApplied`, which checks retries and
    idempotency keys;
  - `outcomes`: as in the seed's `actions`, for later requests;
  - `hidden`: `true` or `false` sends the SDK's visibility event, and ticket reads fail `UNAVAILABLE`
    while it is `true`, as in the app. `ticketConsent`: `"granted"` or `"denied"` for later ticket reads.
    A ticket read error is `failures` with method `tickets.v1.summary` or `tickets.v1.list`;
  - `tickets`: a new `tickets` seed (`stages` and `items`) that later ticket reads answer from.
  - `height`: the frame's height in pixels. It stays until a step asks for `"auto"`, which goes back
    to sizing the frame to its content (the default).

The sandbox probe makes one `fetch` to a URL that carries a per-run token; the driver waits for the
probe's own report, up to three seconds. Only console messages and
frame reports that name that URL, or the one connect-src report the probe produces, are exempt. An
application failure during the probe counts like any other.

Checks the driver runs by itself, in every rendering: the SDK connected; no frame script errors,
CSP violations or navigation reports; no outbound request from the preview and no navigation of the
space's frame (each attempt is listed in the report); no uncaught page errors; no console errors
(unless allowed); the frame's origin is `null`; `fetch` is rejected with `TypeError`; `localStorage`
throws `SecurityError`; and no horizontal overflow in the state the screenshot captures, after the
steps have run.

## States to exercise

- Retried writes: the stand-in answers a retry with the original result only when the operation ID
  and the request match (as the server does). The same ID with another request, including the same
  ID in another collection, is a `CONFLICT`. A retried action gets its first receipt.
- Cached first load: `cachedCollections` for a collection with records; expect the list at once,
  then the same records after the live read.
- Empty data: a seed with the collection empty or absent. Check the empty state's text and that the
  page creates nothing to fill it. Never create records because a snapshot lacks them.
- Pending: `{"host": {"latencyMs": 1500}}` before a click; expect the control disabled with
  `aria-busy`, and the pending row (`omni-working`).
- Failed and retried: `{"host": {"failures": [{"method": "data.v1.create", "code": "UNAVAILABLE",
  "count": 1}]}}`, then the action; expect the error line (`omni-error`) with a retry, and the retry
  to succeed. Use `appliedButLost` to check that a retry with the same key does not duplicate.
- Action in progress and finished: a click on an action control, then `expect_text` on its status;
  `outcome: "hang"` keeps the spinner on, so check that a page with no way out still shows it.
- Read-only viewer: `--read-only`. Write controls must be disabled with the reason shown.

## Narrow widths and light and dark

Run `--width 1440,390` (desktop and phone) and `--scheme light,dark`. The report's
`horizontal_overflow_px` should be 0 at both widths; it is measured after the steps. Also look at the
PNGs: the kit's tokens follow the scheme, so colours that do not change between schemes usually mean
a hard-coded colour in the page.

## The stand-in's API

The page `window.OmnigentPreviewHost` is what the driver drives; the calls below are for maintainers
and for tests that load the stand-in directly:

- `mount({ contract, frameId, nonce, srcdoc, context, seed })`: builds the frame and seeds records;
- `configure({ latencyMs, failures, hold, outcomes, height, theme })`: sets faults and delays; a
  failure rule's `count` must be at least 1;
- `release()`: delivers the answers held by `hold`;
- `connected()`: true once the frame's SDK has its port;
- `log()`, `reports()`, `navigations()`, `received()`: what the host saw, in order;
- `state()`: the collections' current documents.

## Limits of the stand-in

Viewer-owned collections are not modelled: `writeOwnData` is accepted in the seed but does not
allow writes the way the app does for a viewer's own records. Only `writeData` gates record writes.

The stand-in does not gate actions or navigation on a recent user click, as the web host does: a
space's action or navigation request succeeds here without a click, so a check of that gate needs
the real host. Viewer-scoped session data is not modelled either, and tickets are only what the seed lists.

`scripts/fake_host.js` implements the SDK's documented calls against memory. It does not enforce
the revision's schemas or constraints, or the server's access rules beyond the seed's flags. A
failure that the real server would produce must be injected with `failures`. Tests run the
stand-in under Node over a MessagePort (no browser) for the handshake, records, idempotency,
permissions and faults, and check that every SDK method gets an answer. A test also checks that the
extraction of the generated files still succeeds on the web sources.
