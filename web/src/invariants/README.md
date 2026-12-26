# Standing UI and async lifecycle invariants

These tests state rules that stateful UI code must keep however it is
refactored: who owns a resource after a replacement, which of two racing
updates wins, what an unmounted component may still do, and what survives a
viewport crossing the mobile breakpoint. They sit beside the feature tests and
reuse their seams; they do not replace them.

| File                                      | Invariants                                                                                                                                                         |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `chatLifecycle.invariant.test.ts`         | Stream-slot ownership across a replaced stream; a stale snapshot against newer live events; what counts as a request for history.                                  |
| `asyncMediaAndUpdates.invariant.test.tsx` | Session image loads that settle after unmount, object-URL accounting, bounded reloads; session-updates frame order and teardown.                                   |
| `responsiveFocus.invariant.test.tsx`      | Workflow page state across the mobile breakpoint, queued composer focus, accessible names of core actions.                                                         |
| `compatAndPartialData.invariant.test.ts`  | Server capability defaults for an older probe; a failed refresh keeps the last answer; partial PR lists are never complete; sidebar window merges; UUID fallbacks. |
| `parserProperties.invariant.test.ts`      | Round trips for filesystem URLs, file citations and links, mention pills, terminal path words, text search offsets, tab storage keys, routing keys, preview text.  |
| `harness.ts`                              | `createDeferred`, `installControllableViewport`, `createInvariantQueryClient`, `describeUnmountSafeAsync`.                                                         |

## Running

From the repository root:

```sh
pnpm --filter web exec vitest run src/invariants
```

The suite runs under jsdom with no browser and no network. The whole folder
has a budget of 25 seconds of wall time. The stream, compatibility, and parser
files (`chatLifecycle`, `compatAndPartialData`, `parserProperties`) together
have a budget of 12 seconds; on the last measurement they took about 8 seconds
warm, with 0 skipped tests. Tests use deferred promises and fake timers instead
of real waits; keep it that way, so the suite stays fast and its ordering stays
deterministic. Parser files use fixed corpora and round-trip checks, not a
property-testing library.

## Adding a component or hook

A component or hook that starts async work should unmount cleanly while that
work is in flight. Register it with `describeUnmountSafeAsync` inside the test
file closest to its area:

```tsx
const load = createDeferred<Response>();
describeUnmountSafeAsync("ExampleWidget", {
  mount: () => render(<ExampleWidget load={() => load.promise} />),
  settle: (outcome) =>
    outcome === "resolve" ? load.resolve(okResponse()) : load.reject(new Error("down")),
  activity: () => storeWrites.mock.calls.length,
});
```

This adds two cases: the work resolves after unmount, and it rejects after
unmount. Each fails if anything throws, logs through `console.error`, or raises
the `activity` count once the subject is unmounted. Create the deferred in a
`beforeEach` when the cases must not share it. `verify` adds checks after the
work settles, such as what a later mount sees.

For a component whose layout depends on the viewport, leave
`useIsMobileViewport` unmocked and resize instead:

```tsx
const viewport = installControllableViewport(1400);
render(<ExamplePage />);
act(() => viewport.setWidth(600));
// assert, then in afterEach: viewport.restore()
```

## What belongs here

Add a case when a rule should hold for every future change to an area, and
state it as a rule in the test name. Feature behavior and input matrices belong
in the feature's own test file. Do not mock the code whose lifecycle is under
test; mock its network and child components.
