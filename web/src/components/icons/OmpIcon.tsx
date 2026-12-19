import type { SVGProps } from "react";

// omp glyph — a geometric fallback mark for contexts that need a
// currentColor icon rather than the official brand tile (the picker uses
// the official omp.sh favicon via ComposerAgentIcon). An open "O" (the
// runner ring) with a terminal cursor bar in the mouth, currentColor
// like its siblings so it follows the theme. Same viewBox conventions
// as PiIcon (padded 0-624 square).
export function OmpIcon(props: SVGProps<SVGSVGElement>) {
  return (
    <svg viewBox="0 0 624 624" fill="currentColor" aria-hidden="true" {...props}>
      {/* Open ring: two horizontal bars + right gap for the cursor */}
      <path d="M48 152 H376 V240 H48 Z" />
      <path d="M48 384 H376 V472 H48 Z" />
      <path d="M48 240 H136 V384 H48 Z" />
      {/* Terminal cursor bar in the ring's mouth */}
      <path d="M456 152 H576 V472 H456 Z" />
    </svg>
  );
}
