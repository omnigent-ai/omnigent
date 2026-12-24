import { type ComponentPropsWithoutRef, forwardRef } from "react";

/**
 * The attach menu's file picker. Keep it laid out over the + trigger, not display:none:
 * iOS anchors the picker menu to this box, and an empty box falls back to the tapped row.
 */
export const ComposerFileInput = forwardRef<
  HTMLInputElement,
  Omit<ComponentPropsWithoutRef<"input">, "type">
>(function ComposerFileInput(props, ref) {
  return (
    <input
      {...props}
      ref={ref}
      type="file"
      tabIndex={-1}
      aria-hidden
      className="pointer-events-none absolute inset-0 size-full opacity-0"
    />
  );
});
