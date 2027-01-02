import { createContext, useContext } from "react";
import { createPortal } from "react-dom";
import { VideoPlayer, type VideoPlayerProps } from "@/components/VideoPlayer";

/** The element after a message's text that holds its video players. */
export const MessageVideoRowContext = createContext<HTMLElement | null>(null);

/** Plays a linked video below the message, so the player never splits the text. */
export function MessageVideo(props: VideoPlayerProps) {
  const row = useContext(MessageVideoRowContext);
  return row ? createPortal(<VideoPlayer compact className="shrink-0" {...props} />, row) : null;
}
