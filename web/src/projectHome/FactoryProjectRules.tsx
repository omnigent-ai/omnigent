import { FactoryRulesOverview, type RulesSectionKey } from "./FactoryRulesOverview";
import type { FactorySettings } from "@/lib/factoryApi";
import { useRef, useState } from "react";
import {
  BadgeCheckIcon,
  FileTextIcon,
  ListOrderedIcon,
  Settings2Icon,
  UsersIcon,
} from "lucide-react";
import { Link, useSearchParams } from "@/lib/routing";
import { useScrollRestore } from "@/shell/useScrollRestore";

const sections = [
  { key: "mandate", label: "Mandate", icon: FileTextIcon },
  { key: "stages", label: "Stages", icon: ListOrderedIcon },
  { key: "approvals", label: "Who approves what", icon: BadgeCheckIcon },
  { key: "people", label: "Ownership & access", icon: UsersIcon },
  { key: "advanced", label: "Advanced", icon: Settings2Icon },
] as const;

/** Navigation shell only; policy contents and edits remain in their existing owners. */
export function FactoryProjectRules({
  projectId,
  active,
  onTeam,
  onStages,
  onSettings,
  settings,
  owner,
  onMandate,
  onShare,
}: {
  settings: FactorySettings;
  owner: boolean;
  onMandate: () => void;
  onShare: () => void;
  projectId: string;
  active: boolean;
  onTeam: () => void;
  onStages?: () => void;
  onSettings?: () => void;
}) {
  const [search] = useSearchParams();
  const [opened, setOpened] = useState(active);
  if (active && !opened) setOpened(true);
  const requested = search.get("rules_section");
  const selected: RulesSectionKey =
    sections.find(({ key }) => key === requested)?.key ??
    (requested === "tools" ? "advanced" : "mandate");
  const scroll = useRef<HTMLDivElement>(null);
  const onScroll = useScrollRestore(
    scroll,
    active ? JSON.stringify(["factory-rules", projectId, selected]) : null,
    true,
  );
  return (
    <div className="@container/rules mx-auto flex min-h-0 w-full max-w-6xl flex-1 flex-col overflow-hidden px-4 pt-6">
      <div className="flex min-h-0 flex-1 flex-col @min-[48rem]/rules:grid @min-[48rem]/rules:grid-cols-[12rem_minmax(0,1fr)] @min-[48rem]/rules:gap-10">
        <h2 className="sr-only">Rules</h2>
        <nav
          aria-label="Rules sections"
          className="flex shrink-0 gap-1 overflow-x-auto pb-3 @min-[48rem]/rules:flex-col @min-[48rem]/rules:self-start @min-[48rem]/rules:overflow-visible"
        >
          {sections.map(({ key, label, icon: Icon }) => {
            const next = new URLSearchParams(search);
            if (key === "mandate") next.delete("rules_section");
            else next.set("rules_section", key);
            return (
              <Link
                key={key}
                to={`?${next}`}
                aria-current={selected === key ? "page" : undefined}
                className={`flex shrink-0 items-center gap-2 rounded-md px-2 py-1.5 text-sm whitespace-nowrap text-muted-foreground hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring aria-[current=page]:bg-brand-accent/10 aria-[current=page]:font-medium aria-[current=page]:text-brand-accent ${key === "people" ? "@min-[48rem]/rules:mt-2 @min-[48rem]/rules:border-t @min-[48rem]/rules:border-border/60 @min-[48rem]/rules:pt-4" : ""}`}
              >
                <Icon aria-hidden className="size-4 shrink-0" />
                {label}
              </Link>
            );
          })}
        </nav>
        <div
          ref={scroll}
          onScroll={onScroll}
          data-testid="factory-rules-content"
          className="min-h-0 min-w-0 flex-1 overflow-y-auto pb-4 [scrollbar-gutter:stable]"
        >
          <section aria-label="Rules content">
            {opened && (
              <FactoryRulesOverview
                projectId={projectId}
                settings={settings}
                owner={owner}
                active={active}
                onMandate={onMandate}
                onTeam={onTeam}
                onStages={onStages}
                onShare={onShare}
                onSettings={onSettings}
                selected={selected}
              />
            )}
          </section>
        </div>
      </div>
    </div>
  );
}
