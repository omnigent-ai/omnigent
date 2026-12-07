// Otto's composer: the session composer, set up for Otto's one session. It keeps what a
// conversation with Otto needs (model and effort, images, the host it runs on, context
// used) and leaves out what only a coding session has: working directory and branch,
// permission mode, slash commands, @-mentions, goals, plans and workflows.
import { type ClipboardEvent, type RefObject, useEffect, useMemo, useRef } from "react";
import { toast } from "sonner";

import { ComposerAttachments } from "@/components/ComposerAttachments";
import { HostBadge } from "@/components/HostBadge";
import { OttoIcon } from "@/components/icons/OttoIcon";
import { ChatComposer, ComposerSendButton } from "@/components/composer/ChatComposer";
import { ComposerAddMenu } from "@/components/composer/ComposerAddMenu";
import { ComposerContextRing } from "@/components/composer/ComposerContextRing";
import { ScopedSessionHarnessPicker } from "@/components/composer/ScopedSessionComposerControls";
import { useRunnerHealthRegistration, useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { useConversationEntryValue } from "@/hooks/useConversationEntryState";
import { useSession } from "@/hooks/useSession";
import { clipboardFiles, validateAttachments } from "@/lib/attachments";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { ensureConversationStreamed } from "@/store/chatStore";

/** Otto reads images; documents and other files go to a session that has a workspace. */
export const OTTO_IMAGE_ACCEPT = "image/*";
export const OTTO_IMAGES_ONLY_MESSAGE = "Otto can read images only.";

export function OttoComposer({
  sessionId,
  value,
  onChange,
  images,
  onImagesChange,
  onSend,
  sending,
  inputRef,
}: {
  /** Otto's session, or null while it's still being set up. */
  sessionId: string | null;
  value: string;
  onChange: (value: string) => void;
  images: File[];
  onImagesChange: (images: File[]) => void;
  onSend: (text: string, images: File[]) => void;
  sending: boolean;
  inputRef?: RefObject<HTMLTextAreaElement | null>;
}) {
  const fileInputRef = useRef<HTMLInputElement>(null);
  const info = useServerInfo();
  const policy = info === "loading" ? null : (info.filesystem_attachments ?? null);
  const canSend = (value.trim().length > 0 || images.length > 0) && !sending;

  const submit = () => {
    if (!canSend) return;
    onSend(value.trim(), images);
  };
  const addImages = (incoming: File[]) => {
    const offered = incoming.filter((file) => file.type.startsWith("image/"));
    if (offered.length < incoming.length) toast.error(OTTO_IMAGES_ONLY_MESSAGE);
    const { accepted, errors } = validateAttachments(offered, policy);
    errors.forEach((message) => toast.error(message));
    if (accepted.length) onImagesChange([...images, ...accepted]);
  };
  const onPaste = (event: ClipboardEvent<HTMLTextAreaElement>) => {
    const pasted = clipboardFiles(event.clipboardData);
    if (!pasted.length) return;
    event.preventDefault();
    if (sessionId !== null) addImages(pasted);
  };

  return (
    <>
      <input
        ref={fileInputRef}
        type="file"
        multiple
        accept={OTTO_IMAGE_ACCEPT}
        className="hidden"
        data-testid="otto-image-input"
        onChange={(event) => {
          if (event.target.files) addImages(Array.from(event.target.files));
          event.target.value = "";
        }}
      />
      <ChatComposer
        hasContent={images.length > 0}
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
        data-testid="otto-composer"
        input={{
          ref: inputRef,
          value,
          onChange: (event) => onChange(event.currentTarget.value),
          onKeyDown: (event, intent) => {
            if (!intent.shouldSubmitFromKeyboard) return;
            event.preventDefault();
            submit();
          },
          onPaste,
          placeholder: "Ask Otto…",
          "aria-label": "Message Otto",
          autoFocus: true,
        }}
        slots={{
          attachments:
            images.length > 0 ? (
              <ComposerAttachments
                files={images}
                onRemove={(index) => onImagesChange(images.filter((_, at) => at !== index))}
              />
            ) : undefined,
        }}
        actions={{
          leading: (
            <>
              <ComposerAddMenu
                disabled={sessionId === null}
                onAttach={() => fileInputRef.current?.click()}
                showGoal={false}
                showPlan={false}
                planActive={false}
                testIdPrefix="otto"
              />
              {sessionId !== null && <OttoHost sessionId={sessionId} />}
            </>
          ),
          trailing: (
            <>
              {sessionId !== null && <OttoSessionControls sessionId={sessionId} />}
              <ComposerSendButton
                type="button"
                label="Send"
                disabled={!canSend}
                onClick={submit}
                data-testid="otto-send"
              />
            </>
          ),
        }}
      />
    </>
  );
}

/** Where Otto runs. Shown only: moving Otto would move its runner and credential. */
function OttoHost({ sessionId }: { sessionId: string }) {
  return <HostBadge sessionId={sessionId} appearance="composer" readOnly />;
}

/** Context used, then the model and effort of Otto's session, as a session's composer shows them. */
function OttoSessionControls({ sessionId }: { sessionId: string }) {
  const { session } = useSession(sessionId);
  // The picker reads the session's live entry, as an embedded session's composer does.
  useEffect(() => {
    void ensureConversationStreamed(sessionId);
  }, [sessionId]);
  const healthSessions = useMemo(() => [{ id: sessionId }], [sessionId]);
  useRunnerHealthRegistration(healthSessions);
  const runnerOnline = useSessionRunnerOnline(sessionId);
  const contextWindow = useConversationEntryValue(sessionId, (state) => state.contextWindow);
  const tokensUsed = useConversationEntryValue(sessionId, (state) => state.tokensUsed);
  if (session === null) return null;
  return (
    <>
      <ComposerContextRing
        contextWindow={contextWindow ?? session.contextWindow ?? null}
        tokensUsed={tokensUsed ?? session.lastTotalTokens ?? null}
        className="mx-1"
      />
      <ScopedSessionHarnessPicker
        sessionId={sessionId}
        session={session}
        // Otto's session is only ever its owner's; the server refuses anyone else.
        canEdit
        unreachable={false}
        runnerOnline={runnerOnline}
        agentIcon={<OttoIcon className="size-4" aria-hidden />}
      />
    </>
  );
}
