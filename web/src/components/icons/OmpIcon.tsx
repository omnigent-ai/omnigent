import type { SVGProps } from "react";

// omp (oh-my-pi) mark — the official glyph path from the project's published
// favicon (can1357/oh-my-pi, site/public/favicon.svg, MIT), rendered in a
// single currentColor fill so it follows the app theme like its siblings.
// The picker uses the full-colour brand tile via ComposerAgentIcon; this is
// the monochrome fallback for contexts that need a currentColor icon.
export function OmpIcon(props: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 64 64" fill="currentColor" aria-hidden="true" {...props}>
      <path d="M10 14h45v9h-9v33h-9V23h-9v22h-9V23h-9z" />
    </svg>
  );
}
