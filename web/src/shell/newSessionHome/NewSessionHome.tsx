import { lazy, Suspense } from "react";
import { BrandLogo } from "@/components/BrandLogo";
import "./newSessionHome.css";

const FactoryHomeIdeas = lazy(() => import("./FactoryHomeIdeas"));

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
      <BrandLogo variant="eyes" className="h-14 w-auto shrink-0" />
      {/* An explicitly empty deployment heading hides only the text, never the logo. */}
      {heading ? (
        <h1 className="text-3xl font-normal">
          {showGreeting ? greeting + ". " + heading : heading}
        </h1>
      ) : null}
    </header>
  );
}

export function NewSessionFactory({ onChooseIdea }: { onChooseIdea: (prompt: string) => void }) {
  return (
    <Suspense fallback={<div className="home-factory-loading" aria-hidden="true" />}>
      <FactoryHomeIdeas onChooseIdea={onChooseIdea} />
    </Suspense>
  );
}
