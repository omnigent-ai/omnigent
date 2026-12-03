import { A2uiSurface } from "@a2ui/react";
import { MessageProcessor } from "@a2ui/web_core";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { A2uiOpenSurfacesBar } from "@/components/blocks/A2uiOpenSurfacesBar";
import { createA2uiSessionIndex, type OpenSurface } from "@/lib/a2uiSurfaces";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { useChatStore } from "@/store/chatStore";

import A2uiSurfaceBlock from "./A2uiSurfaceBlock";
import { omnigentCatalog } from "./catalog";
import { SurfaceInteractionContext, type SurfaceInteraction } from "./interaction";
import { asReactSurface } from "./reactCatalog";
import { FIXTURE_INSTANCE_ID, mutationItem, OMNIGENT_CATALOG_ID } from "./testFixtures";

vi.mock("@/hooks/usePermissions", () => ({ useCanEdit: () => true }));

afterEach(cleanup);

/** One surface holding every layout the catalog rules below are about. */
const layoutMessages: unknown[] = [
  { version: "1.0", createSurface: { surfaceId: "layout", catalogId: OMNIGENT_CATALOG_ID } },
  {
    version: "1.0",
    updateComponents: {
      surfaceId: "layout",
      components: [
        {
          id: "root",
          component: "Column",
          children: [
            "row",
            "fields",
            "aside",
            "chips",
            "stack",
            "tabs",
            "agree",
            "size",
            "toppings",
            "submit",
          ],
        },
        { id: "row", component: "Row", children: ["icon", "heading"] },
        { id: "icon", component: "Icon", name: "calendar" },
        { id: "heading", component: "Text", text: "#### web-app" },
        { id: "fields", component: "Row", children: ["from", "until"] },
        {
          id: "from",
          component: "TextField",
          label: "From",
          value: { "@path": "/from" },
          weight: 1,
        },
        {
          id: "until",
          component: "TextField",
          label: "Until",
          value: { "@path": "/until" },
          weight: 1,
        },
        { id: "aside", component: "Text", text: "Below the row" },
        { id: "chips", component: "List", direction: "horizontal", children: ["chip"] },
        { id: "chip", component: "Text", text: "First choice" },
        { id: "stack", component: "List", children: ["stacked"] },
        { id: "stacked", component: "Text", text: "Stacked" },
        {
          id: "tabs",
          component: "Tabs",
          tabs: [
            { title: "One", child: "tabOne" },
            { title: "Two", child: "tabTwo" },
          ],
        },
        { id: "tabOne", component: "Text", text: "Tab one" },
        { id: "tabTwo", component: "Text", text: "Tab two" },
        { id: "agree", component: "CheckBox", label: "I agree", value: { "@path": "/agree" } },
        {
          id: "size",
          component: "ChoicePicker",
          label: "Size",
          options: [{ label: "Small", value: "s" }],
          value: { "@path": "/size" },
        },
        {
          id: "toppings",
          component: "ChoicePicker",
          label: "Toppings",
          variant: "multipleSelection",
          options: [{ label: "Cheese", value: "cheese" }],
          value: { "@path": "/toppings" },
        },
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
    updateDataModel: {
      surfaceId: "layout",
      path: "/",
      value: { agree: false, size: [], toppings: [], from: "", until: "" },
    },
  },
];

const LIVE: SurfaceInteraction = { state: "live", consumedComponentIds: [] };

async function renderCatalog() {
  const processor = new MessageProcessor([omnigentCatalog]);
  processor.processMessages(layoutMessages as never);
  render(
    <SurfaceInteractionContext.Provider value={LIVE}>
      <A2uiSurface surface={asReactSurface(processor.getSurface("layout")!)} />
    </SurfaceInteractionContext.Provider>,
  );
  await screen.findByText("Submit");
}

const openSurface: OpenSurface = {
  instanceId: FIXTURE_INSTANCE_ID,
  surfaceId: "booking",
  revision: 1,
  title: "Booking form",
  producer: { kind: "tool", name: "my-agent" },
  interactive: true,
  consumedComponentIds: [],
  consumedRevision: 1,
};

/** The open-forms bar with three forms out of the window, its disclosure expanded. */
async function renderBarList() {
  useChatStore.setState({
    blocks: [],
    a2uiOpenSurfaces: ["Booking form", "Survey", "Feedback"].map((title, position) => ({
      ...openSurface,
      instanceId: `instance_${position}`,
      title,
    })),
  });
  render(
    <CapabilitiesProvider info={{ ...SERVER_INFO_OFFLINE_FALLBACK, features: { a2ui: true } }}>
      <A2uiOpenSurfacesBar />
    </CapabilitiesProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "3 open forms" }));
}

async function renderSurfaceBlock() {
  useChatStore.setState({
    conversationId: "conv_layout",
    blocks: itemsToBlocks([mutationItem({ revision: 1 })]),
    a2uiOpenSurfaces: [openSurface],
    a2uiFetchedMutations: [],
    a2uiFetchFailures: [],
    a2uiIndex: createA2uiSessionIndex(),
  });
  render(<A2uiSurfaceBlock instanceId={FIXTURE_INSTANCE_ID} title="Booking form" />);
  await screen.findByRole("button", { name: "Submit" });
}

const markdownOf = (element: HTMLElement) => element.closest<HTMLElement>(".message-markdown")!;
/** A Text's own box, the parent of its markdown. */
const textBoxOf = (text: string) => markdownOf(screen.getByText(text)).parentElement!;
const weightedRootOf = (label: string) =>
  screen.getByRole("textbox", { name: label }).closest<HTMLElement>("[data-a2ui-weight]")!;
const formRows = () => screen.getAllByRole("button", { name: /^Open form:/ });

interface LayoutRule {
  name: string;
  render: () => Promise<void>;
  elements: () => HTMLElement[];
  classes?: string[];
  absent?: string[];
  style?: Record<string, string>;
}

const RULES: LayoutRule[] = [
  {
    // Plain boxes size to their content on a line or in a Button and fill a Column; the
    // markdown's own size-full only fills the box.
    name: "a Text is its own plain box wherever its parent lays it out",
    render: renderCatalog,
    elements: () =>
      ["web-app", "Below the row", "First choice", "Stacked", "Submit"].map(textBoxOf),
    classes: ["min-w-0"],
    absent: ["size-full", "w-auto!", "h-auto!"],
  },
  {
    name: "a Text's markdown drops the outer margins prose headings add",
    render: renderCatalog,
    elements: () => [markdownOf(screen.getByRole("heading", { name: "web-app" }))],
    classes: ["[&>*:first-child]:mt-0!", "[&>*:last-child]:mb-0!"],
  },
  {
    name: "a Row wraps what overflows its line",
    render: renderCatalog,
    elements: () => [
      document
        .querySelector<HTMLElement>('[data-a2ui-icon="calendar"]')!
        .closest<HTMLElement>(".flex-row")!,
    ],
    classes: ["flex-wrap"],
  },
  {
    // Flex-basis 0 alone would count each as zero wide when the Row breaks its lines.
    name: "weighted Row children keep a minimum width, so a narrow Row wraps them",
    render: renderCatalog,
    elements: () => [weightedRootOf("From"), weightedRootOf("Until")],
    style: { flex: "1 1 0%", minWidth: "min(100%, 10rem)" },
  },
  {
    name: "an Icon centers on its Row's line",
    render: renderCatalog,
    elements: () => [document.querySelector<HTMLElement>('[data-a2ui-icon="calendar"]')!],
    classes: ["self-center"],
  },
  {
    name: "a Button centers its label",
    render: renderCatalog,
    elements: () => [screen.getByRole("button", { name: "Submit" })],
    classes: ["items-center"],
  },
  {
    name: "a Button's label wraps within a narrow form instead of overflowing it",
    render: renderCatalog,
    elements: () => [screen.getByRole("button", { name: "Submit" })],
    classes: ["whitespace-normal", "h-auto", "min-h-8", "max-w-full"],
    absent: ["whitespace-nowrap", "h-8"],
  },
  {
    name: "a tab strip scrolls from its first tab and grows to its triggers",
    render: renderCatalog,
    elements: () => [screen.getByRole("tablist")],
    classes: ["max-w-full", "overflow-x-auto", "justify-start", "max-md:h-auto!"],
    absent: ["justify-center"],
  },
  {
    name: "controls a finger presses get the mobile touch floor",
    render: renderCatalog,
    elements: () => [
      screen.getByRole("button", { name: "Submit" }),
      ...screen.getAllByRole("tab"),
      screen.getByRole("checkbox", { name: "I agree" }).closest("label")!,
      screen.getByRole("radio", { name: "Small" }).closest("label")!,
      screen.getByRole("checkbox", { name: "Cheese" }).closest("label")!,
    ],
    classes: ["mobile-touch-target"],
  },
  {
    name: "a horizontal List scrolls, its items keeping their width",
    render: renderCatalog,
    elements: () => [
      markdownOf(screen.getByText("First choice")).closest<HTMLElement>(".overflow-x-auto")!,
    ],
    classes: ["[&>*>*]:shrink-0"],
  },
  {
    // The region is the rows' nearest ancestor with an id, so the rows sit inside its bound.
    name: "the open-forms bar bounds and scrolls its rows and form together",
    render: renderBarList,
    elements: () => formRows().map((row) => row.closest<HTMLElement>("[id]")!),
    classes: [
      "max-h-[min(36rem,calc(var(--omnigent-viewport-height,100dvh)*0.5))]",
      "overflow-y-auto",
      "overscroll-contain",
    ],
  },
  {
    name: "the open-forms bar's disclosure and rows get the mobile touch floor",
    render: renderBarList,
    elements: () => [screen.getByRole("button", { name: "3 open forms" }), ...formRows()],
    classes: ["mobile-touch-target"],
  },
  {
    name: "a narrow surface header shrinks the producer label before the title",
    render: renderSurfaceBlock,
    elements: () => [screen.getByText("by my-agent")],
    classes: ["min-w-0", "truncate", "shrink-[999]"],
  },
  {
    name: "a narrow surface header keeps the title's room",
    render: renderSurfaceBlock,
    elements: () => [screen.getByText("Booking form", { selector: "header span" })],
    classes: ["min-w-0", "truncate"],
    absent: ["shrink-[999]"],
  },
];

// jsdom does no layout, so each rule pins the classes and styles its layout relies on. A plain
// loop, not it.each, so the titles print in full.
for (const { name, render: renderLayout, elements, classes = [], absent = [], style } of RULES) {
  it(name, async () => {
    await renderLayout();

    const found = elements();
    expect(found.length).toBeGreaterThan(0);
    for (const element of found) {
      for (const className of classes) expect(element).toHaveClass(className);
      for (const className of absent) expect(element).not.toHaveClass(className);
      if (style) expect(element).toHaveStyle(style);
    }
  });
}
