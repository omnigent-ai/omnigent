// Answering an item an agent posted, in place: its questions, or a reply in the viewer's words.

import { SendIcon } from "lucide-react";
import { useState } from "react";
import { AskUserQuestionForm } from "@/components/blocks/AskUserQuestionForm";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { showToast } from "@/components/ui/toast";
import {
  decisionQuestions,
  type Suggestion,
  type SuggestionAnswer,
  type SuggestionDelivery,
} from "@/lib/proactiveInbox";
import { describeSendFailure } from "@/lib/sendFailure";

interface InboxAnswerProps {
  item: Suggestion;
  /** Names the session that gets the answer, e.g. its title. */
  sessionTitle: string;
  answer: (item: Suggestion, reply: SuggestionAnswer) => Promise<SuggestionDelivery>;
}

function useSendAnswer({ item, sessionTitle, answer }: InboxAnswerProps) {
  const [sending, setSending] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const send = async (reply: SuggestionAnswer) => {
    setSending(true);
    setFailure(null);
    try {
      const delivery = await answer(item, reply);
      if ("dismissed" in reply) showToast("Dismissed");
      else if (delivery === "sent") showToast(`Sent to ${sessionTitle}`);
      else showToast(`Saved. ${sessionTitle} gets it when its host is back online.`);
    } catch (error: unknown) {
      setFailure(describeSendFailure(error).message);
    } finally {
      setSending(false);
    }
  };
  return { sending, failure, send };
}

function Failure({ message }: { message: string | null }) {
  if (message === null) return null;
  return (
    <p role="alert" className="text-sm text-status-red">
      {message}
    </p>
  );
}

/** A decision's questions. An unsent answer is kept, as for any question an agent asks. */
export function DecisionForm(props: InboxAnswerProps) {
  const { sending, failure, send } = useSendAnswer(props);
  return (
    <fieldset disabled={sending} aria-busy={sending} className="flex min-w-0 flex-col gap-2">
      <AskUserQuestionForm
        elicitationId={`inbox:${props.item.id}`}
        questions={decisionQuestions(props.item)}
        onSubmit={(answers) =>
          void send({
            answers: Object.fromEntries(
              Object.entries(answers).map(([question, chosen]) => [
                question,
                Array.isArray(chosen) ? chosen.join(", ") : chosen,
              ]),
            ),
          })
        }
        onReject={() => void send({ dismissed: true })}
        rejectLabel="Dismiss"
      />
      <Failure message={failure} />
    </fieldset>
  );
}

/** A reply in the viewer's own words, which also closes the item. */
export function ReplyForm(props: InboxAnswerProps & { onCancel: () => void }) {
  const { sending, failure, send } = useSendAnswer(props);
  const [note, setNote] = useState("");
  const submit = () => {
    if (note.trim()) void send({ note: note.trim() });
  };
  return (
    <fieldset disabled={sending} aria-busy={sending} className="flex min-w-0 flex-col gap-2">
      <Textarea
        autoFocus
        aria-label={`Reply to ${props.sessionTitle}`}
        placeholder={`Reply to ${props.sessionTitle}`}
        value={note}
        onChange={(event) => setNote(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) submit();
        }}
      />
      <Failure message={failure} />
      <div className="flex justify-end gap-1">
        <Button
          variant="outline"
          size="xs"
          onClick={props.onCancel}
          componentId="inbox.reply.cancel"
        >
          Cancel
        </Button>
        <Button size="xs" disabled={!note.trim()} onClick={submit} componentId="inbox.reply.send">
          <SendIcon className="size-3.5" /> Send
        </Button>
      </div>
    </fieldset>
  );
}
