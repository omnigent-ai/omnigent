import { MessageProcessor } from "@a2ui/web_core";
import { describe, expect, it } from "vitest";

import { omnigentCatalog } from "./catalog";
import { expandedComponentCount, MAX_EXPANDED_COMPONENTS } from "./expandedBudget";
import { everyComponentMessages, listFormMessages, OMNIGENT_CATALOG_ID } from "./testFixtures";

function surfaceOf(messages: unknown[], surfaceId: string) {
  const processor = new MessageProcessor([omnigentCatalog]);
  processor.processMessages(messages as never);
  return processor.getSurface(surfaceId)!;
}

const create = (surfaceId: string) => ({
  version: "1.0",
  createSurface: { surfaceId, catalogId: OMNIGENT_CATALOG_ID },
});

describe("expandedComponentCount", () => {
  it("matches the contract's budget", () => {
    expect(MAX_EXPANDED_COMPONENTS).toBe(2000);
  });

  it("counts each template child once per item of its list", () => {
    // root, rows, submit, submitLabel and one row per item.
    expect(expandedComponentCount(surfaceOf(listFormMessages(3), "booking"))).toBe(7);
    expect(expandedComponentCount(surfaceOf(listFormMessages(0), "booking"))).toBe(4);
  });

  it("multiplies nested templates by each item's own list", () => {
    const surface = surfaceOf(
      [
        create("groups"),
        {
          version: "1.0",
          updateComponents: {
            surfaceId: "groups",
            components: [
              {
                id: "root",
                component: "List",
                children: { componentId: "group", path: "/groups" },
              },
              {
                id: "group",
                component: "Column",
                children: { componentId: "member", path: "members" },
              },
              { id: "member", component: "Text", text: { "@path": "name" } },
            ],
          },
        },
        {
          version: "1.0",
          updateDataModel: {
            surfaceId: "groups",
            path: "/groups",
            value: [{ members: [{ name: "a" }, { name: "b" }] }, { members: [{ name: "c" }] }],
          },
        },
      ],
      "groups",
    );

    // root, two groups, three members.
    expect(expandedComponentCount(surface)).toBe(6);
  });

  it("counts a shared child once per reference and walks tab children", () => {
    const surface = surfaceOf(
      [
        create("tabs"),
        {
          version: "1.0",
          updateComponents: {
            surfaceId: "tabs",
            components: [
              {
                id: "root",
                component: "Tabs",
                tabs: [
                  { title: "One", child: "body" },
                  { title: "Two", child: "body" },
                ],
              },
              { id: "body", component: "Text", text: "Shared" },
            ],
          },
        },
      ],
      "tabs",
    );

    expect(expandedComponentCount(surface)).toBe(3);
  });

  it("counts the every-component fixture's whole tree", () => {
    const surface = surfaceOf(everyComponentMessages, "everything");

    expect(expandedComponentCount(surface)).toBe(surface.componentsModel.size);
  });

  it("stops counting just past the limit", () => {
    const surface = surfaceOf(listFormMessages(50_000), "booking");

    expect(expandedComponentCount(surface, 100)).toBe(101);
  });
});
