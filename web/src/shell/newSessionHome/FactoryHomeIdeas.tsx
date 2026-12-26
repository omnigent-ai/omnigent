import { FactoryConfigTemplate } from "@/projectHome/FactoryConfigTemplate";
import { useState } from "react";
import { ArrowRightIcon, ArrowUpIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useInertRef } from "@/hooks/useInertRef";
import { cn } from "@/lib/utils";
import { CUSTOM_HOME_IDEA, HOME_IDEA_SECTIONS, type HomeIdea } from "./homeIdeas";
import { HomeAvatarMarquee } from "./HomeAvatarMarquee";
import type { HomeProjectIdea } from "./useHomeProject";

export interface FactoryHomeIdeasProps {
  onChooseIdea: (idea: HomeIdea) => void;
  /** Custom: a project the person describes in the composer themselves. */
  onChooseCustom: (idea: HomeProjectIdea) => void;
  /** The title of the card the composer is set up from, if any. */
  chosenTitle?: string | null;
  /** While a project is created, the cards can't be chosen. */
  disabled?: boolean;
}

export default function FactoryHomeIdeas({
  onChooseIdea,
  onChooseCustom,
  chosenTitle = null,
  disabled = false,
}: FactoryHomeIdeasProps) {
  const [activeSection, setActiveSection] = useState(HOME_IDEA_SECTIONS[0].id);

  return (
    <section className="home-factory" aria-labelledby="home-factory-heading">
      <div className="home-factory-intro">
        <div className="home-factory-copy">
          <Badge variant="secondary" className="home-new-badge text-sm font-normal">
            New
          </Badge>
          <h2 id="home-factory-heading" className="text-2xl font-normal">
            Build your Agent Factory
          </h2>
          <p className="text-ui">
            Bring specialized agents together to tackle projects and automate everyday work. Pick an
            idea to start a project. Its Lead plans the work with you first.
          </p>
        </div>
        <HomeAvatarMarquee />
      </div>
      <HomeIdeaCard
        idea={CUSTOM_HOME_IDEA}
        className="home-idea-card-custom"
        chosen={chosenTitle === CUSTOM_HOME_IDEA.title}
        disabled={disabled}
        onClick={() => onChooseCustom(CUSTOM_HOME_IDEA)}
      />
      {!chosenTitle && (
        <FactoryConfigTemplate
          projectId={null}
          disabled={disabled}
          onChoose={(template) =>
            onChooseCustom({ title: "Import YAML file", defaultName: "Imported Factory", template })
          }
        />
      )}
      <Tabs value={activeSection} onValueChange={setActiveSection} className="home-ideas">
        <div className="home-ideas-tab-scroll">
          <TabsList variant="pill" aria-label="Project idea categories" className="home-ideas-tabs">
            {HOME_IDEA_SECTIONS.map((section) => (
              <TabsTrigger key={section.id} value={section.id}>
                {section.title}
              </TabsTrigger>
            ))}
          </TabsList>
        </div>
        <div className="home-idea-panels">
          {HOME_IDEA_SECTIONS.map((section) => (
            <FactoryIdeaPanel
              key={section.id}
              section={section}
              active={section.id === activeSection}
              onChooseIdea={onChooseIdea}
              chosenTitle={chosenTitle}
              disabled={disabled}
            />
          ))}
        </div>
      </Tabs>
    </section>
  );
}

function FactoryIdeaPanel({
  section,
  active,
  onChooseIdea,
  chosenTitle,
  disabled,
}: Required<Omit<FactoryHomeIdeasProps, "onChooseCustom">> & {
  section: (typeof HOME_IDEA_SECTIONS)[number];
  active: boolean;
}) {
  return (
    <TabsContent
      asChild
      value={section.id}
      forceMount
      aria-hidden={!active}
      tabIndex={active ? 0 : -1}
      className="home-idea-panel @container"
    >
      <div ref={useInertRef<HTMLDivElement>(!active)}>
        <div
          className={cn(
            "grid grid-cols-1 gap-4 @min-[400px]:grid-cols-2",
            section.columns,
            section.rows,
          )}
        >
          {[...section.cards]
            .sort((left, right) => Number(!!right.emphasized) - Number(!!left.emphasized))
            .map((idea) => (
              <HomeIdeaCard
                key={idea.title}
                idea={idea}
                tabIndex={active ? 0 : -1}
                className={cn(idea.emphasized && "home-idea-card-featured", idea.placement)}
                chosen={idea.title === chosenTitle}
                disabled={disabled}
                onClick={() => onChooseIdea(idea)}
              />
            ))}
        </div>
      </div>
    </TabsContent>
  );
}

function HomeIdeaCard({
  idea,
  className,
  tabIndex,
  chosen,
  disabled,
  onClick,
}: {
  idea: Pick<HomeIdea, "title" | "description" | "icons">;
  className?: string;
  tabIndex?: number;
  chosen: boolean;
  disabled: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      tabIndex={tabIndex}
      className={cn("home-idea-card", className)}
      data-chosen={chosen || undefined}
      disabled={disabled}
      onClick={onClick}
    >
      <span className="flex gap-2" aria-hidden="true">
        {idea.icons.map((Icon, index) => (
          <Icon key={Icon.displayName ?? index} size={22} strokeWidth={1.6} />
        ))}
      </span>
      <span className="home-idea-card-copy">
        <span className="home-idea-card-title text-ui font-medium">{idea.title}</span>
        <span className="home-idea-card-description text-sm">{idea.description}</span>
        <span className="home-idea-card-cta text-sm" aria-hidden={!chosen || undefined}>
          {chosen ? (
            <>
              <ArrowUpIcon className="size-3.5" aria-hidden="true" />
              In the composer
            </>
          ) : (
            <>
              Start project
              <ArrowRightIcon className="size-3.5" aria-hidden="true" />
            </>
          )}
        </span>
      </span>
    </button>
  );
}
