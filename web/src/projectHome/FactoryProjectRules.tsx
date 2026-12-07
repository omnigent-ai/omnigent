import { FactoryRulesOverview } from "./FactoryRulesOverview";
import type { FactorySettings } from "@/lib/factoryApi";
import { useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Link, useSearchParams } from "@/lib/routing";
import { useScrollRestore } from "@/shell/useScrollRestore";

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
  const selected = search.get("rules_section") === "tools" ? "tools" : "overview";
  const scroll = useRef<HTMLDivElement>(null);
  const onScroll = useScrollRestore(
    scroll,
    active ? JSON.stringify(["factory-rules", projectId, selected]) : null,
    true,
  );
  return (
    <div className="flex min-h-0 flex-1 flex-col px-4 pt-4">
      <h2 className="text-lg font-medium">Rules</h2>
      <nav aria-label="Rules sections" className="flex shrink-0 flex-wrap gap-3 py-3">
        {(
          [
            ["overview", "Overview"],
            ["tools", "Project tools"],
          ] as const
        ).map(([key, label]) => {
          const next = new URLSearchParams(search);
          if (key === "overview") next.delete("rules_section");
          else next.set("rules_section", key);
          return (
            <Link
              key={key}
              to={`?${next}`}
              aria-current={selected === key ? "page" : undefined}
              className="rounded px-2 py-1 text-sm hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring aria-[current=page]:bg-muted aria-[current=page]:font-medium"
            >
              {label}
            </Link>
          );
        })}
      </nav>
      <div
        ref={scroll}
        onScroll={onScroll}
        data-testid="factory-rules-content"
        className="min-h-0 flex-1 overflow-y-auto pb-4"
      >
        <section aria-label="Rules overview" hidden={selected !== "overview"}>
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
            />
          )}
        </section>
        <section
          aria-label="Rules project tools"
          hidden={selected !== "tools"}
          className="space-y-3"
        >
          <p className="text-sm text-muted-foreground">
            These shortcuts open the same dialogs used elsewhere in the project.
          </p>
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" onClick={onTeam}>
              Open Team
            </Button>
            {onStages && (
              <Button variant="outline" onClick={onStages}>
                Edit stages
              </Button>
            )}
            {onSettings && (
              <Button variant="outline" onClick={onSettings}>
                Project settings
              </Button>
            )}
          </div>
        </section>
      </div>
    </div>
  );
}
