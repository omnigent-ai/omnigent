import { forwardRef, type ComponentProps } from "react";
import { WandSparklesIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

/** Pill button that asks the agent to address review feedback (comments, Docs). */
export const AgentReviewButton = forwardRef<
  HTMLButtonElement,
  Omit<ComponentProps<typeof Button>, "variant" | "size">
>(function AgentReviewButton({ className, children, ...props }, ref) {
  return (
    <Button
      ref={ref}
      type="button"
      variant="outline"
      size="xs"
      className={cn("rounded-full px-3 gap-1.5", className)}
      {...props}
    >
      <WandSparklesIcon className="size-3.5" />
      {children}
    </Button>
  );
});
