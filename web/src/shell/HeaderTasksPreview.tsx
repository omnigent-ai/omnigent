// The session header's task preview, where floating panes leave the chat pane no row above its
// thread. Elsewhere the thread pins the preview instead; useTasksPreviewPlacement decides both.

import { useSessionTasks } from "@/hooks/useSessionTasks";

import { ChatTasksPreview, useTasksPreviewPlacement } from "./ChatTasksPreview";

export function HeaderTasksPreview({ conversationId }: { conversationId: string }) {
  // The task reads mount only for the header placement, so other layouts make no requests here.
  if (useTasksPreviewPlacement() !== "header") return null;
  return <HeaderTasksChip conversationId={conversationId} />;
}

function HeaderTasksChip({ conversationId }: { conversationId: string }) {
  const tasks = useSessionTasks(conversationId, true);
  return (
    <ChatTasksPreview
      conversationId={conversationId}
      tasks={tasks}
      placement="header"
      // The chip gives up its width before the session title does, down to a short chip.
      className="w-[28rem] max-w-[35vw] min-w-28 shrink-[100]"
    />
  );
}
