import { Suspense } from "react";
import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";
import { retryingChunk } from "@/components/BrowserPane/designTools/retryingChunk";
import { BrandLogo } from "@/components/BrandLogo";
import "./newSessionHome.css";

interface FactoryHomeIdeasProps {
  onChooseIdea: (prompt: string) => void;
}

const factoryHomeIdeas = retryingChunk<FactoryHomeIdeasProps>(() =>
  import("./FactoryHomeIdeas").then((module) => module.default),
);

export function NewSessionGreeting({
  heading,
  showGreeting,
}: {
  heading: string;
  showGreeting: boolean;
}) {
  const hour = new Date().getHours();
  const greeting = hour < 12 ? "Good morning" : hour < 17 ? "Good afternoon" : "Good evening";
  return (
    <header className="new-session-home-heading">
      <BrandLogo variant="eyes" className="h-[52px] w-auto shrink-0" />
      {/* An explicitly empty deployment heading hides only the text, never the logo. */}
      {heading ? (
        <h1 className="text-3xl font-normal">
          {showGreeting ? greeting + ". " + heading : heading}
        </h1>
      ) : null}
    </header>
  );
}

export function NewSessionFactory({ onChooseIdea }: FactoryHomeIdeasProps) {
  const FactoryHomeIdeas = factoryHomeIdeas.useComponent();
  return (
    <RenderErrorBoundary name="Factory ideas" fallback={null}>
      <Suspense fallback={<div className="home-factory-loading" aria-hidden="true" />}>
        <FactoryHomeIdeas onChooseIdea={onChooseIdea} />
      </Suspense>
    </RenderErrorBoundary>
  );
}
