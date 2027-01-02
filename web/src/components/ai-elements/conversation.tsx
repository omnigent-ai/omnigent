"use client";

import { TraceExpansionContext } from "./TraceDisclosureTrigger";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { UIMessage } from "ai";
import { ArrowDownIcon, DownloadIcon } from "lucide-react";
import type { ComponentProps, ReactNode } from "react";
import { useCallback, useLayoutEffect, useMemo } from "react";
import { StickToBottom, useStickToBottomContext } from "use-stick-to-bottom";

export type ConversationProps = ComponentProps<typeof StickToBottom>;

/** StickToBottom's bottom-lock controls, for descendants that reposition the scroll. */
export interface ConversationScrollLock {
  stopScroll: () => void;
  state: { isAtBottom: boolean; escapedFromLock: boolean };
}

// Module handle so non-React scroll helpers (deep links, activity rail,
// Cmd+Alt nav) can release the bottom-lock without Conversation context.
let activeScrollLock: ConversationScrollLock | null = null;

/**
 * Release StickToBottom's bottom-lock so a programmatic scroll is not
 * overridden by the next content-resize ``scrollToBottom``. No-op outside a conversation.
 */
export function releaseConversationScrollLock(): void {
  if (!activeScrollLock) return;
  activeScrollLock.stopScroll();
  activeScrollLock.state.isAtBottom = false;
  activeScrollLock.state.escapedFromLock = true;
}

/** Manual trace expansion pauses the same conversation that owns the clicked row. */
const ScrollLockBridge = ({ children }: { children: ReactNode }) => {
  const ctx = useStickToBottomContext() as ReturnType<typeof useStickToBottomContext> &
    ConversationScrollLock;
  const value = useMemo(
    () => ({ stopScroll: ctx.stopScroll, state: ctx.state }),
    [ctx.stopScroll, ctx.state],
  );
  // Layout so the module handle is live before sibling/parent useEffects
  // (message deep links) try to scroll away from the bottom.
  useLayoutEffect(() => {
    activeScrollLock = value;
    return () => {
      if (activeScrollLock === value) activeScrollLock = null;
    };
  }, [value]);
  return (
    <TraceExpansionContext.Provider value={ctx.stopScroll}>
      {children}
    </TraceExpansionContext.Provider>
  );
};

export const Conversation = ({ className, children, ...props }: ConversationProps) => (
  <StickToBottom
    className={cn("relative flex-1 overflow-y-hidden", className)}
    initial="instant"
    resize="instant"
    role="log"
    data-testid="chat-message-list"
    {...props}
  >
    {typeof children === "function" ? children : <ScrollLockBridge>{children}</ScrollLockBridge>}
  </StickToBottom>
);

export type ConversationContentProps = ComponentProps<typeof StickToBottom.Content>;

export const ConversationContent = ({ className, ...props }: ConversationContentProps) => (
  <StickToBottom.Content className={cn("flex flex-col gap-8 px-6 py-4", className)} {...props} />
);

export type ConversationEmptyStateProps = ComponentProps<"div"> & {
  title?: string;
  description?: string;
  icon?: React.ReactNode;
};

export const ConversationEmptyState = ({
  className,
  title = "No messages yet",
  description = "Start a conversation to see messages here",
  icon,
  children,
  ...props
}: ConversationEmptyStateProps) => (
  <div
    className={cn(
      "flex size-full flex-col items-center justify-center gap-3 p-8 text-center",
      className,
    )}
    {...props}
  >
    {children ?? (
      <>
        {icon && <div className="text-muted-foreground">{icon}</div>}
        <div className="space-y-1.5">
          <h3 className="text-2xl font-medium tracking-[-0.02em]">{title}</h3>
          {description && <p className="text-muted-foreground text-ui">{description}</p>}
        </div>
      </>
    )}
  </div>
);

export type ConversationScrollButtonProps = ComponentProps<typeof Button>;

export const ConversationScrollButton = ({
  className,
  ...props
}: ConversationScrollButtonProps) => {
  const { isAtBottom, scrollToBottom } = useStickToBottomContext();

  const handleScrollToBottom = useCallback(() => {
    scrollToBottom("instant");
  }, [scrollToBottom]);

  return (
    !isAtBottom && (
      <Button
        className={cn(
          "absolute bottom-4 left-[50%] translate-x-[-50%] rounded-full",
          // Keep the fill OPAQUE on hover. The outline variant's hover (bg-muted)
          // is a translucent black wash (--muted is #0000000f), so over the chat
          // content behind it the button reads as transparent on hover. Hover
          // feedback comes from a brightness filter instead, which stays opaque.
          "bg-background hover:bg-background hover:brightness-95",
          "dark:bg-background dark:hover:bg-background dark:hover:brightness-125",
          className,
        )}
        onClick={handleScrollToBottom}
        size="icon-sm"
        type="button"
        variant="outline"
        data-testid="chat-scroll-to-bottom"
        {...props}
      >
        <ArrowDownIcon className="size-4" />
      </Button>
    )
  );
};

const getMessageText = (message: UIMessage): string =>
  message.parts
    .filter((part) => part.type === "text")
    .map((part) => part.text)
    .join("");

export type ConversationDownloadProps = Omit<ComponentProps<typeof Button>, "onClick"> & {
  messages: UIMessage[];
  filename?: string;
  formatMessage?: (message: UIMessage, index: number) => string;
};

const defaultFormatMessage = (message: UIMessage): string => {
  const roleLabel = message.role.charAt(0).toUpperCase() + message.role.slice(1);
  return `**${roleLabel}:** ${getMessageText(message)}`;
};

export const messagesToMarkdown = (
  messages: UIMessage[],
  formatMessage: (message: UIMessage, index: number) => string = defaultFormatMessage,
): string => messages.map((msg, i) => formatMessage(msg, i)).join("\n\n");

export const ConversationDownload = ({
  messages,
  filename = "conversation.md",
  formatMessage = defaultFormatMessage,
  className,
  children,
  ...props
}: ConversationDownloadProps) => {
  const handleDownload = useCallback(() => {
    const markdown = messagesToMarkdown(messages, formatMessage);
    const blob = new Blob([markdown], { type: "text/markdown" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.append(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  }, [messages, filename, formatMessage]);

  return (
    <Button
      className={cn(
        "absolute top-4 right-4 rounded-full dark:bg-background dark:hover:bg-muted",
        className,
      )}
      onClick={handleDownload}
      size="icon"
      type="button"
      variant="outline"
      {...props}
    >
      {children ?? <DownloadIcon className="size-4" />}
    </Button>
  );
};
