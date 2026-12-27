import { type ComponentPropsWithoutRef, forwardRef } from "react";

/**
 * The attach menu's file picker, laid out over the + trigger rather than display:none.
 * Newer iOS anchors the picker to this box; older iOS uses the tap, which the menu keeps up.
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
