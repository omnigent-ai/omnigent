import {
  BellIcon,
  BotIcon,
  BugIcon,
  CalendarIcon,
  ClockIcon,
  GitPullRequestIcon,
  MailIcon,
  PuzzleIcon,
  SparklesIcon,
  TerminalIcon,
  type LucideIcon,
} from "lucide-react";
import type { ComponentType } from "react";
import type { ExtensionCatalogItem } from "@/extensions/types";
import { TRIGGER_SOURCES, TRIGGER_TEMPLATES, type TriggerSource } from "./triggerTemplates";

export interface AutomationTemplateCard {
  id: string;
  title: string;
  description: string;
  needs: string | null;
  icon: ComponentType<{ className?: string }>;
  iconClassName: string;
  trigger?: TriggerSource;
  prefill: { name: string; prompt: string; schedule?: string };
  testId: string;
}

const EXTENSION_TEMPLATE_ICONS: Record<string, LucideIcon> = {
  bell: BellIcon,
  bot: BotIcon,
  bug: BugIcon,
  calendar: CalendarIcon,
  clock: ClockIcon,
  "git-pull-request": GitPullRequestIcon,
  mail: MailIcon,
  puzzle: PuzzleIcon,
  sparkles: SparklesIcon,
  terminal: TerminalIcon,
};

// Shared by the full gallery and the empty-state preview.
export const AUTOMATION_TEMPLATES: AutomationTemplateCard[] = TRIGGER_SOURCES.map((source) => ({
  id: source,
  title: TRIGGER_TEMPLATES[source].title,
  description: TRIGGER_TEMPLATES[source].description,
  icon: TRIGGER_TEMPLATES[source].icon,
  iconClassName: TRIGGER_TEMPLATES[source].iconClassName,
  trigger: source,
  prefill: { name: TRIGGER_TEMPLATES[source].name, prompt: "" },
  needs: `Requires ${TRIGGER_TEMPLATES[source].toolsExample}.`,
  testId: `suggestion-trigger-${source}`,
}));

/**
 * Merge built-in trigger templates (minus any hidden by installed extensions)
 * with extension-contributed schedule templates, ordered deterministically.
 */
export function resolveAutomationTemplates(
  extensions: readonly ExtensionCatalogItem[],
  triggersSupported: boolean,
): AutomationTemplateCard[] {
  const hiddenBuiltins = new Set<string>();
  for (const extension of extensions) {
    for (const id of extension.hidden_automation_templates ?? []) {
      hiddenBuiltins.add(id);
    }
  }
  const builtins = triggersSupported
    ? AUTOMATION_TEMPLATES.filter((template) => !hiddenBuiltins.has(template.id))
    : [];

  const seen = new Set<string>(builtins.map((template) => template.id));
  const contributed = extensions
    .flatMap((extension) => extension.automation_templates ?? [])
    .sort((left, right) => left.order - right.order || left.id.localeCompare(right.id))
    .filter((item) => {
      if (seen.has(item.id)) return false;
      seen.add(item.id);
      return true;
    })
    .map<AutomationTemplateCard>((item) => ({
      id: item.id,
      title: item.title,
      description: item.description,
      needs: item.needs,
      icon: EXTENSION_TEMPLATE_ICONS[item.icon ?? ""] ?? SparklesIcon,
      iconClassName: "text-foreground",
      prefill: {
        name: item.name ?? item.title,
        prompt: item.prompt,
        ...(item.schedule ? { schedule: item.schedule } : {}),
      },
      testId: `suggestion-template-${item.id}`,
    }));

  return [...builtins, ...contributed];
}
