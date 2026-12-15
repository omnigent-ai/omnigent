import { useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useInertRef } from "@/hooks/useInertRef";
import { cn } from "@/lib/utils";
import { HOME_IDEA_SECTIONS } from "./homeIdeas";
import { HomeAvatarMarquee } from "./HomeAvatarMarquee";

export default function FactoryHomeIdeas({
  onChooseIdea,
}: {
  onChooseIdea: (prompt: string) => void;
}) {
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
            Bring specialized agents together to tackle projects and automate everyday work. Pick a
            project idea from the choices below.
          </p>
        </div>
        <HomeAvatarMarquee />
      </div>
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
}: {
  section: (typeof HOME_IDEA_SECTIONS)[number];
  active: boolean;
  onChooseIdea: (prompt: string) => void;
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
            .map((idea) => {
              const Icon = idea.icon;
              return (
                <button
                  key={idea.title}
                  type="button"
                  tabIndex={active ? 0 : -1}
                  className={cn(
                    "home-idea-card",
                    idea.emphasized && "home-idea-card-featured",
                    idea.placement,
                  )}
                  onClick={() =>
                    onChooseIdea(
                      idea.title +
                        ". " +
                        idea.description +
                        "\n\nHelp me scope the work and make a plan before making changes.",
                    )
                  }
                >
                  <Icon size={22} strokeWidth={1.6} aria-hidden="true" />
                  <span className="home-idea-card-copy">
                    <span className="home-idea-card-title text-ui font-medium">{idea.title}</span>
                    <span className="home-idea-card-description text-sm">{idea.description}</span>
                  </span>
                </button>
              );
            })}
        </div>
      </div>
    </TabsContent>
  );
}
