// The Main setup page's illustrations: an example conversation and what Main does. Static
// artwork in the theme's colors; nothing here reads session data.
import { CheckIcon } from "lucide-react";

import starfish from "@/assets/omnigent-starfish-icon.png";
import { cn } from "@/lib/utils";

function MainAvatar() {
  return <img src={starfish} alt="" className="size-5 shrink-0" />;
}

function Bubble({ from, children }: { from: "you" | "main"; children: React.ReactNode }) {
  return from === "you" ? (
    <div className="max-w-[85%] self-end rounded-2xl rounded-br-sm bg-foreground px-3 py-2 text-background">
      {children}
    </div>
  ) : (
    <div className="flex max-w-[85%] gap-2 self-start rounded-2xl rounded-bl-sm border border-border bg-card px-3 py-2">
      <MainAvatar />
      <span>{children}</span>
    </div>
  );
}

/** An example of talking to Main while it works, shown before the user has one. */
export function MainSessionConversationPreview() {
  return (
    <div
      role="img"
      aria-label="Example: you ask Main to fix a flaky test, it starts a session for it, answers another question meanwhile, and reports the pull request."
      className="flex flex-col gap-2.5 rounded-2xl border border-brand-accent/20 bg-gradient-to-b from-brand-accent/[0.06] to-transparent p-4 text-ui"
    >
      <Bubble from="you">Fix the flaky test in billing, and open a PR.</Bubble>
      <Bubble from="main">
        On it: I started a session for that. I’ll tell you when the PR is up.
      </Bubble>
      <span className="ml-7 inline-flex items-center gap-1.5 self-start rounded-full border border-border bg-card px-2.5 py-0.5 text-xs">
        <span className="size-1.5 rounded-full bg-emerald-500" aria-hidden />
        Fix flaky billing test · running
      </span>
      <Bubble from="you">Meanwhile, what’s blocking PR #42?</Bubble>
      <span className="-mt-1.5 self-end text-xs text-muted-foreground">
        sent while it was working
      </span>
      <Bubble from="main">
        It’s waiting on your review of the migration. Want me to summarize the diff?
      </Bubble>
      <Bubble from="main">
        <CheckIcon className="mr-1 inline size-3.5 text-emerald-600" aria-hidden />
        The billing fix is ready: PR #57.
      </Bubble>
    </div>
  );
}

const ART_STROKE = "stroke-brand-accent";

function AskArt() {
  return (
    <svg width="170" height="90" viewBox="0 0 170 90" fill="none" aria-hidden>
      <rect x="10" y="14" width="110" height="26" rx="13" className="fill-card stroke-border" />
      <rect x="22" y="24" width="70" height="6" rx="3" className="fill-muted-foreground/30" />
      <rect x="50" y="50" width="110" height="26" rx="13" className="fill-foreground" />
      <rect x="62" y="60" width="60" height="6" rx="3" className="fill-background/40" />
      <path
        d="M150 20l8-8M150 20l8 8"
        className={ART_STROKE}
        strokeWidth="3"
        strokeLinecap="round"
      />
      <circle cx="140" cy="27" r="5" className="fill-brand-accent" />
    </svg>
  );
}

function DelegateArt() {
  return (
    <svg width="170" height="96" viewBox="0 0 170 96" fill="none" aria-hidden>
      <circle cx="30" cy="48" r="16" className={cn("fill-card", ART_STROKE)} strokeWidth="2" />
      <path d="M24 48l4 4 8-8" className={ART_STROKE} strokeWidth="3" />
      <path
        d="M46 48C80 48 90 18 120 18M46 48H120M46 48C80 48 90 78 120 78"
        className={ART_STROKE}
        strokeWidth="2"
        strokeDasharray="4 4"
      />
      {[8, 38, 68].map((y) => (
        <rect
          key={y}
          x="120"
          y={y}
          width="40"
          height="20"
          rx="6"
          className="fill-card stroke-border"
        />
      ))}
    </svg>
  );
}

function WatchArt() {
  return (
    <svg width="170" height="96" viewBox="0 0 170 96" fill="none" aria-hidden>
      <rect x="24" y="16" width="122" height="64" rx="10" className="fill-card stroke-border" />
      {[
        { y: 34, width: 60, dot: "fill-emerald-500" },
        { y: 50, width: 74, dot: "fill-amber-500" },
        { y: 66, width: 48, dot: "fill-muted-foreground/60" },
      ].map(({ y, width, dot }) => (
        <g key={y}>
          <circle cx="42" cy={y} r="5" className={dot} />
          <rect
            x="54"
            y={y - 3}
            width={width}
            height="6"
            rx="3"
            className="fill-muted-foreground/30"
          />
        </g>
      ))}
      <circle cx="146" cy="18" r="11" className="fill-brand-accent" />
      <text
        x="146"
        y="22.5"
        fontSize="12"
        textAnchor="middle"
        fontWeight="700"
        className="fill-white"
      >
        1
      </text>
    </svg>
  );
}

const EXPLAINERS = [
  {
    title: "Ask anytime",
    text: "No waiting for a turn to end: what you type reaches it right away.",
    Art: AskArt,
  },
  {
    title: "Hands off long work",
    text: "Builds, tests and reviews run in their own sessions while it stays free.",
    Art: DelegateArt,
  },
  {
    title: "Keeps watch",
    text: "Follows your sessions and tells you when one needs you.",
    Art: WatchArt,
  },
];

/** What Main does, as three illustrated cards. */
export function MainSessionExplainers() {
  return (
    <section aria-labelledby="main-session-explainers" className="flex flex-col gap-3">
      <h2
        id="main-session-explainers"
        className="text-xs font-semibold tracking-wider text-muted-foreground uppercase"
      >
        What Main does
      </h2>
      <div className="grid gap-4 sm:grid-cols-3">
        {EXPLAINERS.map(({ title, text, Art }) => (
          <div key={title} className="overflow-hidden rounded-xl border border-border bg-card">
            <div className="grid h-28 place-items-center border-b border-brand-accent/15 bg-brand-accent/[0.06]">
              <Art />
            </div>
            <div className="flex flex-col gap-1 p-4">
              <h3 className="text-sm font-semibold">{title}</h3>
              <p className="text-ui text-muted-foreground">{text}</p>
            </div>
          </div>
        ))}
      </div>
    </section>
  );
}
