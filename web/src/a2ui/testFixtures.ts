// Test fixtures shaped exactly like the A2UI contract's API JSON.
import type { A2uiSurfaceMutationItem } from "@/lib/conversationItems";

import { OMNIGENT_CATALOG_ID } from "./catalog/ids";

export { OMNIGENT_CATALOG_ID };
export const FIXTURE_INSTANCE_ID = "9f1c0e5f7a0141d2b3c4d5e6f7a8b9c0";

/** A booking form: a date field, a note, and a submit button bound to both. */
export const bookingFormMessages: unknown[] = [
  {
    version: "1.0",
    createSurface: {
      surfaceId: "booking",
      catalogId: OMNIGENT_CATALOG_ID,
      metadata: { extensions: { omnigent_title: "Booking form" } },
    },
  },
  {
    version: "1.0",
    updateComponents: {
      surfaceId: "booking",
      components: [
        { id: "root", component: "Column", children: ["heading", "date", "note", "submit"] },
        { id: "heading", component: "Text", text: "Pick a date" },
        {
          id: "date",
          component: "DateTimeInput",
          value: { "@path": "/date" },
          enableDate: true,
          label: "Date",
        },
        { id: "note", component: "TextField", label: "Note", value: { "@path": "/note" } },
        { id: "submitLabel", component: "Text", text: "Submit" },
        {
          id: "submit",
          component: "Button",
          child: "submitLabel",
          variant: "primary",
          action: {
            event: {
              name: "submit",
              context: { date: { "@path": "/date" }, note: { "@path": "/note" } },
            },
          },
        },
      ],
    },
  },
  {
    version: "1.0",
    updateDataModel: { surfaceId: "booking", path: "/", value: { date: "2026-12-04", note: "" } },
  },
];

export function mutationItem(
  overrides: Partial<A2uiSurfaceMutationItem> & { revision: number },
): A2uiSurfaceMutationItem {
  const revision = overrides.revision;
  return {
    id: `item_rev${revision}`,
    type: "a2ui_surface_mutation",
    response_id: "resp_1",
    status: "completed",
    created_at: 1796138657.1 + revision,
    instance_id: FIXTURE_INSTANCE_ID,
    surface_id: "booking",
    op_id: `call_${revision}`,
    owner_invocation_id: null,
    producer: { kind: "tool", name: "my-agent" },
    title: "Booking form",
    catalog_id: OMNIGENT_CATALOG_ID,
    interactive: true,
    closed: false,
    messages: revision === 1 ? bookingFormMessages : [],
    ...overrides,
  };
}

/** One surface using every catalog component, bound to a small data model. */
export const everyComponentMessages: unknown[] = [
  { version: "1.0", createSurface: { surfaceId: "everything", catalogId: OMNIGENT_CATALOG_ID } },
  {
    version: "1.0",
    updateComponents: {
      surfaceId: "everything",
      components: [
        {
          id: "root",
          component: "Column",
          children: [
            "heading",
            "icon",
            "row",
            "list",
            "card",
            "tabs",
            "divider",
            "volume",
            "submit",
          ],
        },
        { id: "heading", component: "Text", text: "Pick a **date**" },
        {
          id: "icon",
          component: "Icon",
          name: "calendar",
          "@accessibility": { label: "Calendar" },
        },
        { id: "row", component: "Row", children: ["name", "notes", "secret"] },
        { id: "name", component: "TextField", label: "Name", value: { "@path": "/name" } },
        {
          id: "notes",
          component: "TextField",
          label: "Notes",
          variant: "longText",
          value: { "@path": "/notes" },
        },
        {
          id: "secret",
          component: "TextField",
          label: "Code",
          variant: "obscured",
          value: { "@path": "/code" },
        },
        { id: "list", component: "List", children: ["agree"] },
        { id: "agree", component: "CheckBox", label: "I agree", value: { "@path": "/agree" } },
        { id: "card", component: "Card", child: "date" },
        {
          id: "date",
          component: "DateTimeInput",
          label: "Date",
          enableDate: true,
          value: { "@path": "/date" },
        },
        {
          id: "tabs",
          component: "Tabs",
          tabs: [
            { title: "Size", child: "size" },
            { title: "Toppings", child: "toppings" },
          ],
        },
        {
          id: "size",
          component: "ChoicePicker",
          label: "Size",
          options: [
            { label: "Small", value: "s" },
            { label: "Large", value: "l" },
          ],
          value: { "@path": "/size" },
        },
        {
          id: "toppings",
          component: "ChoicePicker",
          label: "Toppings",
          variant: "multipleSelection",
          options: [
            { label: "Cheese", value: "cheese" },
            { label: "Olives", value: "olives" },
          ],
          value: { "@path": "/toppings" },
        },
        { id: "divider", component: "Divider" },
        {
          id: "volume",
          component: "Slider",
          label: "Volume",
          min: 0,
          max: 10,
          value: { "@path": "/volume" },
        },
        { id: "submitLabel", component: "Text", text: "Submit" },
        {
          id: "submit",
          component: "Button",
          child: "submitLabel",
          variant: "primary",
          action: { event: { name: "submit", context: { name: { "@path": "/name" } } } },
        },
      ],
    },
  },
  {
    version: "1.0",
    updateDataModel: {
      surfaceId: "everything",
      path: "/",
      value: {
        name: "",
        notes: "",
        code: "",
        agree: false,
        date: "2026-12-04",
        size: ["s"],
        toppings: [],
        volume: 3,
      },
    },
  },
];

/** A form listing `/items` through a List template, one Text per item, and a submit button. */
export function listFormMessages(itemCount: number): unknown[] {
  return [
    { version: "1.0", createSurface: { surfaceId: "booking", catalogId: OMNIGENT_CATALOG_ID } },
    {
      version: "1.0",
      updateComponents: {
        surfaceId: "booking",
        components: [
          { id: "root", component: "Column", children: ["rows", "submit"] },
          { id: "rows", component: "List", children: { componentId: "row", path: "/items" } },
          { id: "row", component: "Text", text: { "@path": "name" } },
          { id: "submitLabel", component: "Text", text: "Submit" },
          {
            id: "submit",
            component: "Button",
            child: "submitLabel",
            action: { event: { name: "submit" } },
          },
        ],
      },
    },
    {
      version: "1.0",
      updateDataModel: { surfaceId: "booking", path: "/items", value: listItems(itemCount) },
    },
  ];
}

export function listItems(count: number): { name: string }[] {
  return Array.from({ length: count }, (_, position) => ({ name: `item ${position}` }));
}
