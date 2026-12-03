import { describe, expect, it } from "vitest";

import { A2uiSurfaceIndex } from "@/lib/a2uiSurfaceIndex";

import { rendererFor, syncInstance } from "./sessionRenderer";
import { FIXTURE_INSTANCE_ID, mutationItem, OMNIGENT_CATALOG_ID } from "./testFixtures";

function failsToRender(messages: unknown[]): boolean {
  const index = new A2uiSurfaceIndex();
  index.add(mutationItem({ revision: 1, messages }));
  const renderer = rendererFor(index);
  syncInstance(renderer, index, FIXTURE_INSTANCE_ID);
  return renderer.failed.has(FIXTURE_INSTANCE_ID);
}

const create = (components?: unknown[]) => ({
  version: "1.0",
  createSurface: {
    surfaceId: "s1",
    catalogId: OMNIGENT_CATALOG_ID,
    ...(components && { components }),
  },
});

describe("syncInstance", () => {
  it("fails an instance that uses a component the catalog doesn't define, wherever it's declared", () => {
    const image = { id: "root", component: "Image", url: "https://example.com/a.png" };

    expect(failsToRender([create([image])])).toBe(true);
    expect(
      failsToRender([
        create(),
        { version: "1.0", updateComponents: { surfaceId: "s1", components: [image] } },
      ]),
    ).toBe(true);
    expect(failsToRender([create([{ id: "root", component: "Text", text: "hi" }])])).toBe(false);
  });

  // DateTimeInput values are local wall-clock times, as the server requires; bound values
  // in the data model aren't checked on either side.
  const dateTime = { value: "", enableDate: true, enableTime: true };
  const time = { value: "", enableTime: true };
  it.each([
    {
      name: "a value with an offset",
      props: { ...dateTime, value: "2026-01-01T09:30:00-05:00" },
      fails: true,
    },
    { name: "a time min with Z", props: { ...time, min: "09:30:00Z" }, fails: true },
    {
      name: "a max with an offset",
      props: { ...dateTime, max: "2026-01-01T09:30:00+02:00" },
      fails: true,
    },
    {
      name: "a max with a compact offset",
      props: { ...dateTime, max: "2026-01-01T09:30+0200" },
      fails: true,
    },
    {
      name: "a local date-time value",
      props: { ...dateTime, value: "2026-01-01T09:30" },
      fails: false,
    },
    // Only an uppercase T separates date and time, on both sides; a native input shows nothing else.
    {
      name: "a lowercase t date-time value",
      props: { ...dateTime, value: "2026-12-02t09:30" },
      fails: true,
    },
    {
      name: "a lowercase t date-time max",
      props: { ...dateTime, max: "2026-12-02t09:30" },
      fails: true,
    },
    { name: "a local time min", props: { ...time, min: "09:30" }, fails: false },
    {
      name: "a bare date max",
      props: { value: "", enableDate: true, max: "2026-12-31" },
      fails: false,
    },
    { name: "a bound value", props: { ...dateTime, value: { "@path": "/when" } }, fails: false },
  ])("is a local wall-clock time: $name", ({ props, fails }) => {
    expect(failsToRender([create([{ id: "root", component: "DateTimeInput", ...props }])])).toBe(
      fails,
    );
  });

  // The parity fixture holds the 8-deep and 9-deep cases; this one proves the walk can't
  // overflow the stack.
  it("fails an instance that nests function calls to a hostile depth", () => {
    let value: unknown = "deep";
    for (let level = 0; level < 5000; level++) value = { "@call": "formatString", args: { value } };

    expect(failsToRender([create([{ id: "root", component: "Text", text: value }])])).toBe(true);
  });

  it("counts calls nested through args only, not calls side by side", () => {
    const not = (value: unknown) => ({ "@call": "not", args: { value } });
    const siblings = Array.from({ length: 12 }, (_, at) => ({
      id: `c${at}`,
      component: "CheckBox",
      label: "x",
      value: not(true),
    }));

    expect(
      failsToRender([
        create([
          { id: "root", component: "Column", children: siblings.map(({ id }) => id) },
          ...siblings,
        ]),
      ]),
    ).toBe(false);
  });

  // One CheckBox whose value ands many `not` calls: well within the server's 500 components
  // and 64 KB a call, so a batch the server could send.
  const andOfNots = (nots: number) => ({
    "@call": "and",
    args: {
      values: Array.from({ length: nots }, () => ({ "@call": "not", args: { value: true } })),
    },
  });
  const checkBox = (id: string, nots: number) => ({
    id,
    component: "CheckBox",
    label: "x",
    value: andOfNots(nots),
  });

  it("fails a revision holding more function calls than the batch limit, as the server does", () => {
    // The `and` is a call too: 999 nots make 1000 calls, 1000 make 1001.
    expect(failsToRender([create([checkBox("root", 999)])])).toBe(false);
    expect(failsToRender([create([checkBox("root", 1000)])])).toBe(true);
  });

  it("counts calls per revision, so revisions applied together keep their own limits", () => {
    const index = new A2uiSurfaceIndex();
    index.add(mutationItem({ revision: 1, messages: [create([checkBox("root", 699)])] }));
    index.add(
      mutationItem({
        revision: 2,
        messages: [
          {
            version: "1.0",
            updateComponents: { surfaceId: "s1", components: [checkBox("root", 699)] },
          },
        ],
      }),
    );
    const renderer = rendererFor(index);

    // 700 calls each, 1400 together: both revisions apply in one sync.
    syncInstance(renderer, index, FIXTURE_INSTANCE_ID);

    expect(renderer.failed.has(FIXTURE_INSTANCE_ID)).toBe(false);
    expect(renderer.applied.get(FIXTURE_INSTANCE_ID)).toBe(2);
  });
});
