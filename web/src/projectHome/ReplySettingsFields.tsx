import { useId, useState } from "react";
import {
  useMutation,
  useQueryClient,
  type InfiniteData,
  type QueryKey,
} from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  writeErrorMessage,
  type Page,
  type ReplySettings,
  type ReplySettingsView,
} from "@/lib/factoryApi";

const REPLY_OPTIONS = [
  [
    "allow_lead_reply",
    "Allow Lead to reply",
    "The Lead may reply where an event came from. Off blocks every reply; events still reach the Lead.",
  ],
  [
    "ask_ticket_link",
    "Ask Lead to post link to Factory ticket",
    "When the Lead creates or finds a ticket, it’s asked to reply with the ticket ID as a link.",
  ],
  ["post_as_bot", "Post as @omni", "The Lead’s replies come from the @omni bot."],
] as const;

/** The three reply boxes; the server, not this group, decides what a saved value means. */
export function ReplySettingsFields({
  value,
  botAvailable,
  editable,
  onChange,
}: {
  value: ReplySettings;
  botAvailable: boolean;
  editable: boolean;
  onChange: (value: ReplySettings) => void;
}) {
  const id = useId();
  return (
    <fieldset className="space-y-2">
      <legend className="font-medium">Lead replies</legend>
      {REPLY_OPTIONS.filter(([key]) => key !== "post_as_bot" || botAvailable).map(
        ([key, label, help]) => (
          <div key={key} className="flex items-start gap-2">
            <Checkbox
              id={`${id}-${key}`}
              className="mt-0.5"
              checked={!!value[key]}
              disabled={!editable || (key !== "allow_lead_reply" && !value.allow_lead_reply)}
              onCheckedChange={(checked) => onChange({ ...value, [key]: checked === true })}
              aria-describedby={`${id}-${key}-help`}
            />
            <div>
              <label htmlFor={`${id}-${key}`}>{label}</label>
              <p id={`${id}-${key}-help`} className="text-xs text-muted-foreground">
                {help}
              </p>
            </div>
          </div>
        ),
      )}
    </fieldset>
  );
}

/** One connection's group and Save: sends the boxes as set, then shows the server's reply. */
export function ReplySettingsSection<Row extends ReplySettingsView & { id: string }>({
  row,
  editable,
  label,
  queryKey,
  save,
}: {
  row: Row;
  editable: boolean;
  label: string;
  queryKey: QueryKey;
  save: (settings: ReplySettings) => Promise<Row>;
}) {
  const client = useQueryClient();
  const [draft, setDraft] = useState<ReplySettings | null>(null);
  const saving = useMutation({
    mutationFn: save,
    onSuccess: (saved) =>
      client.setQueryData<InfiniteData<Page<Row>>>(
        queryKey,
        (data) =>
          data && {
            ...data,
            pages: data.pages.map((page) => ({
              ...page,
              data: page.data.map((current) => (current.id === saved.id ? saved : current)),
            })),
          },
      ),
    // A failed save leaves the server's last values showing.
    onSettled: () => setDraft(null),
  });
  // A server that predates reply settings sends none, so show no group rather than guess.
  if (typeof row.allow_lead_reply !== "boolean") return null;
  return (
    <div className="space-y-2 pt-2">
      <ReplySettingsFields
        value={draft ?? row}
        botAvailable={row.post_as_bot_available}
        editable={editable && !saving.isPending}
        onChange={setDraft}
      />
      {editable && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={!draft}
          loading={saving.isPending}
          onClick={() => draft && saving.mutate(draft)}
          aria-label={`Save reply settings for ${label}`}
        >
          Save
        </Button>
      )}
      {saving.isError && (
        <p role="alert" className="text-destructive text-sm">
          {writeErrorMessage(saving.error)}
        </p>
      )}
    </div>
  );
}
