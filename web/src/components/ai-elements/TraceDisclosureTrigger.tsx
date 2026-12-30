import { createContext, useContext, type ComponentProps } from "react";
import { CollapsibleTrigger } from "@/components/ui/collapsible";
import { nearestScrollParent } from "@/lib/scrollParent";

/** Each transcript owns its own follow-to-bottom behavior. */
export const TraceExpansionContext = createContext<(() => void) | undefined>(undefined);

const anchorTimers = new WeakMap<HTMLElement, number>();

export function TraceDisclosureTrigger({
  onClick,
  ...props
}: ComponentProps<typeof CollapsibleTrigger>) {
  const pauseFollow = useContext(TraceExpansionContext);
  return (
    <CollapsibleTrigger
      {...props}
      onClick={(event) => {
        onClick?.(event);
        if (event.defaultPrevented || event.currentTarget.getAttribute("aria-expanded") !== "false")
          return;
        pauseFollow?.();

        // Hold native anchoring through the expansion animation. Virtualized lists manage their own.
        const scroller = nearestScrollParent(event.currentTarget);
        if (!scroller || scroller.hasAttribute("data-virtualized-transcript")) return;
        scroller.setAttribute("data-expanding-trace", "");
        window.clearTimeout(anchorTimers.get(scroller));
        anchorTimers.set(
          scroller,
          window.setTimeout(() => {
            scroller.removeAttribute("data-expanding-trace");
            anchorTimers.delete(scroller);
          }, 400),
        );
      }}
    />
  );
}
