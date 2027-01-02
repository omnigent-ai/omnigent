import { render } from "@testing-library/react";
import { CalendarIcon, SparklesIcon } from "lucide-react";
import { describe, expect, it } from "vitest";
import type { ExtensionAutomationTemplate, ExtensionCatalogItem } from "@/extensions/types";
import { AUTOMATION_TEMPLATES, resolveAutomationTemplates } from "./automationTemplates";

function makeExtension(
  id: string,
  templates: ExtensionAutomationTemplate[] = [],
  hidden: string[] = [],
): ExtensionCatalogItem {
  return {
    object: "extension",
    id,
    display_name: id,
    distribution: `omnigent-${id}`,
    version: "1.0.0",
    extension_api: 1,
    status: "enabled",
    permissions: [],
    pages: [],
    primary_navigation: [],
    automation_templates: templates,
    hidden_automation_templates: hidden,
    browser: {
      declared: false,
      has_styles: false,
      digest: null,
      script_url: null,
      style_url: null,
    },
  };
}

function makeTemplate(
  id: string,
  overrides: Partial<ExtensionAutomationTemplate> = {},
): ExtensionAutomationTemplate {
  return {
    id,
    title: id,
    description: `Description for ${id}`,
    name: null,
    prompt: `Prompt for ${id}`,
    schedule: null,
    needs: null,
    icon: null,
    order: 500,
    ...overrides,
  };
}

describe("resolveAutomationTemplates", () => {
  it("falls back safely to SparklesIcon for Object.prototype names, unknown icons, and null", () => {
    const ext = makeExtension("acme.icons", [
      makeTemplate("acme.icons.a", { icon: "constructor", order: 1 }),
      makeTemplate("acme.icons.b", { icon: "hasOwnProperty", order: 2 }),
      makeTemplate("acme.icons.c", { icon: "nonexistent-icon", order: 3 }),
      makeTemplate("acme.icons.d", { icon: null, order: 4 }),
      makeTemplate("acme.icons.e", { icon: "calendar", order: 5 }),
    ]);

    const cards = resolveAutomationTemplates([ext], false);
    expect(cards.map((c) => c.icon)).toEqual([
      SparklesIcon,
      SparklesIcon,
      SparklesIcon,
      SparklesIcon,
      CalendarIcon,
    ]);
    for (const card of cards) {
      const Icon = card.icon;
      const { container } = render(<Icon className="size-4" />);
      expect(container.querySelector("svg")).not.toBeNull();
    }
  });

  it("unions hidden built-ins across extensions, tie-breaks equal orders by id, and falls back name to title", () => {
    const extA = makeExtension(
      "acme.a",
      [
        makeTemplate("acme.a.zeta", { title: "Zeta", order: 100 }),
        makeTemplate("acme.a.alpha", { title: "Alpha", name: "Custom Alpha", order: 100 }),
      ],
      ["jira", "slack"],
    );
    const extB = makeExtension(
      "acme.b",
      [makeTemplate("acme.b.first", { title: "First", order: 50 })],
      ["github", "linear", "pagerduty", "google_calendar"],
    );

    const cards = resolveAutomationTemplates([extA, extB], true);
    expect(cards.map((c) => c.id)).toEqual(["acme.b.first", "acme.a.alpha", "acme.a.zeta"]);
    expect(cards.map((c) => c.prefill.name)).toEqual(["First", "Custom Alpha", "Zeta"]);
  });

  it("keeps extension schedule templates when trigger automations are unavailable", () => {
    const ext = makeExtension("acme.sched", [
      makeTemplate("acme.sched.daily", { schedule: "FREQ=DAILY;BYHOUR=9;BYMINUTE=0" }),
    ]);

    const withTriggers = resolveAutomationTemplates([ext], true);
    const withoutTriggers = resolveAutomationTemplates([ext], false);
    expect(withTriggers.length).toBe(AUTOMATION_TEMPLATES.length + 1);
    expect(withoutTriggers.map((c) => c.id)).toEqual(["acme.sched.daily"]);
    expect(withoutTriggers[0].prefill.schedule).toBe("FREQ=DAILY;BYHOUR=9;BYMINUTE=0");
  });
});
