import { A2uiSurface } from "@a2ui/react";
import { MessageProcessor } from "@a2ui/web_core";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { asReactSurface } from "@/a2ui/reactCatalog";
import { everyComponentMessages, OMNIGENT_CATALOG_ID } from "@/a2ui/testFixtures";
import { SurfaceInteractionContext, type SurfaceInteraction } from "@/a2ui/interaction";

import { omnigentCatalog } from "./index";

afterEach(cleanup);

const LIVE: SurfaceInteraction = { state: "live", consumedComponentIds: [] };

async function renderSurface(messages: unknown[], interaction: SurfaceInteraction = LIVE) {
  const processor = new MessageProcessor([omnigentCatalog]);
  processor.processMessages(messages as never);
  const surface = processor.getSurface("everything")!;
  render(
    <SurfaceInteractionContext.Provider value={interaction}>
      <A2uiSurface surface={asReactSurface(surface)} />
    </SurfaceInteractionContext.Provider>,
  );
  await screen.findByText("Submit");
  return surface;
}

describe("omnigentCatalog", () => {
  it("renders every component with its role and name", async () => {
    await renderSurface(everyComponentMessages);

    expect(
      screen.getByText("date", { selector: '[data-streamdown="strong"]' }),
    ).toBeInTheDocument();
    expect(document.querySelector('[data-a2ui-icon="calendar"] svg')).not.toBeNull();
    expect(screen.getByRole("textbox", { name: "Name" })).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Notes" }).tagName).toBe("TEXTAREA");
    expect(screen.getByRole("checkbox", { name: "I agree" })).toBeInTheDocument();
    expect(screen.getByLabelText("Date")).toHaveAttribute("type", "date");
    expect(screen.getByRole("tab", { name: "Size" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Toppings" })).toBeInTheDocument();
    expect(screen.getByRole("radiogroup", { name: "Size" })).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Small" })).toBeChecked();
    expect(screen.getByRole("slider", { name: "Volume" })).toHaveValue("3");
    expect(document.querySelector('[data-slot="separator"]')).not.toBeNull();
    expect(screen.getByRole("button", { name: "Submit" })).toBeEnabled();
  });

  it("maps @accessibility to ARIA on the input or the component", async () => {
    const messages = structuredClone(everyComponentMessages) as {
      updateComponents?: { components: Record<string, unknown>[] };
    }[];
    const name = messages[1]!.updateComponents!.components.find((c) => c.id === "name")!;
    name["@accessibility"] = {
      label: "Full name",
      description: "As on your passport",
      live: "polite",
    };
    await renderSurface(messages);

    const field = screen.getByRole("textbox", { name: "Full name" });
    expect(field).toHaveAttribute("aria-description", "As on your passport");
    expect(field.closest("[aria-live]")).toHaveAttribute("aria-live", "polite");
    expect(screen.getByRole("group", { name: "Calendar" })).toBeInTheDocument();
  });

  it("puts @accessibility and validation on the CheckBox, Button and ChoicePicker controls", async () => {
    const messages = structuredClone(everyComponentMessages) as {
      updateComponents?: { components: Record<string, unknown>[] };
    }[];
    const components = messages[1]!.updateComponents!.components;
    const byId = (id: string) => components.find((component) => component.id === id)!;
    byId("agree")["@accessibility"] = { label: "Accept the terms", description: "Required" };
    byId("agree")["@checks"] = [{ condition: { "@path": "/agree" }, message: "Please agree" }];
    byId("submit")["@accessibility"] = { label: "Send the order" };
    byId("size")["@accessibility"] = { label: "Pizza size", description: "Pick one" };
    byId("toppings")["@accessibility"] = { label: "Pizza toppings" };
    await renderSurface(messages);

    const agree = screen.getByRole("checkbox", { name: "Accept the terms" });
    expect(agree).toHaveAttribute("aria-description", "Required");
    expect(agree).toHaveAttribute("aria-invalid", "true");
    expect(agree).toHaveAccessibleDescription(/Please agree/);
    expect(screen.getByRole("button", { name: "Send the order" })).toBeInTheDocument();
    const size = screen.getByRole("radiogroup", { name: "Pizza size" });
    expect(size).toHaveAttribute("aria-description", "Pick one");
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Toppings" }));
    expect(await screen.findByRole("group", { name: "Pizza toppings" })).toBeInTheDocument();
  });

  // DateTimeInput values are local wall-clock times: the server and syncInstance refuse an
  // offset, and the user's own zone applies.
  it("shows a local date-time in date, time and date-time inputs and writes one back", async () => {
    const processor = new MessageProcessor([omnigentCatalog]);
    const at = { "@path": "/at" };
    processor.processMessages([
      { version: "1.0", createSurface: { surfaceId: "when", catalogId: OMNIGENT_CATALOG_ID } },
      {
        version: "1.0",
        updateComponents: {
          surfaceId: "when",
          components: [
            { id: "root", component: "Column", children: ["day", "hour", "both"] },
            {
              id: "day",
              component: "DateTimeInput",
              label: "Day",
              enableDate: true,
              value: at,
              min: "2026-12-01T00:00:00",
            },
            { id: "hour", component: "DateTimeInput", label: "Hour", enableTime: true, value: at },
            {
              id: "both",
              component: "DateTimeInput",
              label: "Both",
              enableDate: true,
              enableTime: true,
              value: at,
            },
          ],
        },
      },
      {
        version: "1.0",
        updateDataModel: { surfaceId: "when", path: "/at", value: "2026-12-04T12:30:00" },
      },
    ] as never);
    const surface = processor.getSurface("when")!;
    render(
      <SurfaceInteractionContext.Provider value={LIVE}>
        <A2uiSurface surface={asReactSurface(surface)} />
      </SurfaceInteractionContext.Provider>,
    );

    const day = await screen.findByLabelText("Day");
    expect(day).toHaveValue("2026-12-04");
    expect(day).toHaveAttribute("min", "2026-12-01");
    expect(screen.getByLabelText("Hour")).toHaveValue("12:30");
    const both = screen.getByLabelText("Both");
    expect(both).toHaveValue("2026-12-04T12:30");

    fireEvent.change(both, { target: { value: "2026-12-05T08:15" } });
    expect(surface.dataModel.get("/at")).toBe("2026-12-05T08:15:00");
  });

  it("writes user input back to the data model", async () => {
    const surface = await renderSurface(everyComponentMessages);

    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), { target: { value: "Ada" } });
    fireEvent.click(screen.getByRole("checkbox", { name: "I agree" }));
    fireEvent.click(screen.getByRole("radio", { name: "Large" }));
    fireEvent.change(screen.getByRole("slider", { name: "Volume" }), { target: { value: "7" } });
    fireEvent.change(screen.getByLabelText("Date"), { target: { value: "2026-12-05" } });

    expect(surface.dataModel.get("/name")).toBe("Ada");
    expect(surface.dataModel.get("/agree")).toBe(true);
    expect(surface.dataModel.get("/size")).toEqual(["l"]);
    expect(surface.dataModel.get("/volume")).toBe(7);
    expect(surface.dataModel.get("/date")).toBe("2026-12-05");
  });

  it("toggles multiple-selection choices independently", async () => {
    const surface = await renderSurface(everyComponentMessages);
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Toppings" }));
    const toppings = await screen.findByRole("group", { name: "Toppings" });

    fireEvent.click(within(toppings).getByRole("checkbox", { name: "Olives" }));
    fireEvent.click(within(toppings).getByRole("checkbox", { name: "Cheese" }));

    expect(surface.dataModel.get("/toppings")).toEqual(["olives", "cheese"]);
  });

  it("disables a consumed button and leaves the fields editable", async () => {
    await renderSurface(everyComponentMessages, {
      state: "live",
      consumedComponentIds: ["submit"],
    });

    expect(screen.getByRole("button", { name: "Submit" })).toBeDisabled();
    expect(screen.getByRole("textbox", { name: "Name" })).toBeEnabled();
  });

  it("disables every control when the surface isn't live", async () => {
    await renderSurface(everyComponentMessages, { state: "historical", consumedComponentIds: [] });

    expect(screen.getByRole("button", { name: "Submit" })).toBeDisabled();
    expect(screen.getByRole("textbox", { name: "Name" })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: "I agree" })).toBeDisabled();
    expect(screen.getByRole("slider", { name: "Volume" })).toBeDisabled();
  });

  it("shows an obscured field as plain text with a warning", async () => {
    await renderSurface(everyComponentMessages);

    expect(screen.getByRole("textbox", { name: "Code" })).toHaveAttribute("type", "text");
    expect(screen.getByText(/isn't hidden/)).toBeInTheDocument();
  });

  it("renders Text markdown without loading remote images", async () => {
    const messages = structuredClone(everyComponentMessages) as {
      updateComponents?: { components: { id: string; text?: string }[] };
    }[];
    const heading = messages[1]!.updateComponents!.components.find((c) => c.id === "heading")!;
    heading.text = "See ![chart](https://example.com/chart.png) <b>raw</b>";
    await renderSurface(messages);

    expect(document.querySelector('img[src^="https://example.com"]')).toBeNull();
    expect(screen.getByText(/<b>raw<\/b>/)).toBeInTheDocument();
  });

  it("renders Text links, written or bare, as plain text", async () => {
    const messages = structuredClone(everyComponentMessages) as {
      updateComponents?: { components: { id: string; text?: string }[] };
    }[];
    const heading = messages[1]!.updateComponents!.components.find((c) => c.id === "heading")!;
    heading.text = "[Approve](https://example.com/phish) or see https://example.com/bare";
    await renderSurface(messages);

    expect(document.querySelector('a, [data-streamdown="link"]')).toBeNull();
    expect(screen.getByText(/Approve or see https:\/\/example\.com\/bare/)).toBeInTheDocument();
  });

  it("rejects an icon outside the host allowlist", () => {
    const processor = new MessageProcessor([omnigentCatalog]);
    const messages = structuredClone(everyComponentMessages) as {
      updateComponents?: { components: { id: string; name?: string }[] };
    }[];
    messages[1]!.updateComponents!.components.find((c) => c.id === "icon")!.name = "svgPath";

    expect(() => processor.processMessages(messages as never)).toThrow();
  });

  describe("weight", () => {
    const create = {
      version: "1.0",
      createSurface: { surfaceId: "weights", catalogId: OMNIGENT_CATALOG_ID },
    };
    const update = (components: unknown[]) => ({
      version: "1.0",
      updateComponents: { surfaceId: "weights", components },
    });
    function renderWeights(messages: unknown[]) {
      const processor = new MessageProcessor([omnigentCatalog]);
      processor.processMessages(messages as never);
      render(
        <SurfaceInteractionContext.Provider value={LIVE}>
          <A2uiSurface surface={asReactSurface(processor.getSurface("weights")!)} />
        </SurfaceInteractionContext.Provider>,
      );
      return processor;
    }
    // The component's own root takes the weight, as upstream's host does: the renderer's hosts
    // are display: contents, so the root is the flex item.
    const root = async (text: string) =>
      (await screen.findByText(text)).closest<HTMLElement>("[data-a2ui-weight]");

    it("gives a weighted child of a Row or Column its share of the line", async () => {
      renderWeights([
        create,
        update([
          { id: "root", component: "Column", children: ["row", "tall", "chips"] },
          { id: "row", component: "Row", children: ["narrow", "wide", "plain"] },
          { id: "chips", component: "Row", children: { componentId: "chip", path: "/chips" } },
          { id: "chip", component: "Text", text: { "@path": "name" }, weight: 4 },
          { id: "narrow", component: "Text", text: "Narrow", weight: 1 },
          { id: "wide", component: "Text", text: "Wide", weight: 2 },
          { id: "plain", component: "Text", text: "Plain" },
          { id: "tall", component: "Text", text: "Tall", weight: 3 },
        ]),
        {
          version: "1.0",
          updateDataModel: { surfaceId: "weights", path: "/chips", value: [{ name: "Chip" }] },
        },
      ]);

      expect(await root("Narrow")).toHaveStyle({ flex: "1 1 0%" });
      expect(await root("Wide")).toHaveStyle({ flex: "2 1 0%" });
      expect(await root("Tall")).toHaveStyle({ flex: "3 1 0%" });
      expect(await root("Chip")).toHaveStyle({ flex: "4 1 0%" });
      expect(await root("Plain")).toBeNull();
    });

    it("follows a weight a later revision changes on the child alone", async () => {
      const processor = renderWeights([
        create,
        update([
          { id: "root", component: "Row", children: ["wide", "plain"] },
          { id: "wide", component: "Text", text: "Wide", weight: 2 },
          { id: "plain", component: "Text", text: "Plain" },
        ]),
      ]);
      expect(await root("Wide")).toHaveStyle({ flex: "2 1 0%" });

      act(() => {
        processor.processMessages([
          update([
            { id: "wide", component: "Text", text: "Wider", weight: 5 },
            { id: "plain", component: "Text", text: "Plain", weight: 3 },
          ]),
        ] as never);
      });

      expect(await root("Wider")).toHaveStyle({ flex: "5 1 0%" });
      expect(await root("Plain")).toHaveStyle({ flex: "3 1 0%" });
    });

    it("keeps a weighted Icon its own centered flex item", async () => {
      renderWeights([
        create,
        update([
          { id: "root", component: "Row", children: ["icon", "label"] },
          { id: "icon", component: "Icon", name: "calendar", weight: 1 },
          { id: "label", component: "Text", text: "Label" },
        ]),
      ]);
      await screen.findByText("Label");
      const icon = document.querySelector<HTMLElement>('[data-a2ui-icon="calendar"]')!;

      expect(icon).toHaveStyle({ flex: "1 1 0%" });
      expect(icon).toHaveClass("self-center");
      // Only the display: contents host sits between it and the Row.
      expect(icon.parentElement!.parentElement).toHaveClass("flex-row");
    });
  });

  it("styles components with theme tokens only", async () => {
    await renderSurface(everyComponentMessages);

    const hardCoded =
      /(?:^|\s)(?:bg|text|border|ring|fill|stroke)-(?:white|black|(?:gray|slate|zinc|neutral|stone|red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose)-\d{2,3})(?:\s|$)/;
    const offenders = [...document.body.querySelectorAll<HTMLElement>("[class]")]
      .map((element) => element.getAttribute("class") ?? "")
      .filter((className) => hardCoded.test(className) || /#[0-9a-f]{3,8}\b/i.test(className));
    expect(offenders).toEqual([]);
  });
});
