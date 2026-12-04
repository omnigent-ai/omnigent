// Otto's "Ask first" cards: the approval prompts its write tools raise on Otto's session.
//
// Each prompt carries an `assistant_card` extra with the whole payload: every argument the
// call will send, in order, plus the exact arguments. The card shows all of it, so what the
// person confirms is what runs. A prompt without a card still shows, so it can be answered.

/** What an "Ask first" card changes. */
export type OttoCardAction =
  "project_create" | "ticket_create" | "ticket_update" | "role_session_open" | "sessions_archive";

const CARD_ACTIONS: readonly OttoCardAction[] = [
  "project_create",
  "ticket_create",
  "ticket_update",
  "role_session_open",
  "sessions_archive",
];

export interface OttoPromptField {
  key: string;
  label: string;
  value: string | string[];
}

export interface OttoPrompt {
  elicitationId: string;
  /** What Otto will do, such as "File ticket". */
  title: string;
  /** Null for a prompt that came without a card. */
  action: OttoCardAction | null;
  project: { id: string; name: string } | null;
  fields: OttoPromptField[];
  /** The sessions an archive covers; empty for other actions. */
  items: { id: string; title: string }[];
  /** Who asked Otto to do it, such as "web-app Lead", when an agent did. */
  requestedBy: string | null;
  /** The exact arguments the call sends, for the "Exact request" view. */
  exactRequest: string | null;
  /** The prompt's own description, shown for a prompt without a card. */
  message: string | null;
}

/** The card format this client knows. */
const CARD_VERSION = 1;
const UNCARDED_TITLE = "Otto wants to go ahead";

function record(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function text(value: unknown): string | null {
  return typeof value === "string" && value.trim() !== "" ? value : null;
}

/** A field value as the person reads it. A value the server didn't format is still shown. */
function fieldValue(value: unknown): string | string[] {
  if (Array.isArray(value)) return value.map((entry) => fieldValue(entry)).flat();
  if (typeof value === "string") return value;
  if (value === null || value === undefined) return "";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

function fieldsOf(value: unknown): OttoPromptField[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((entry, index): OttoPromptField[] => {
    const field = record(entry);
    if (field === null) return [];
    const key = text(field.key) ?? `field-${index}`;
    return [{ key, label: text(field.label) ?? key, value: fieldValue(field.value) }];
  });
}

function itemsOf(value: unknown): { id: string; title: string }[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((entry) => {
    const item = record(entry);
    const id = item === null ? null : text(item.id);
    if (item === null || id === null) return [];
    // A session whose name couldn't be looked up still shows, by its id.
    return [{ id, title: text(item.title) ?? id }];
  });
}

function projectOf(value: unknown): { id: string; name: string } | null {
  const project = record(value);
  const id = project === null ? null : text(project.id);
  if (project === null || id === null) return null;
  return { id, name: text(project.name) ?? id };
}

function exactRequestOf(value: unknown): string | null {
  const args = record(value);
  return args === null ? null : JSON.stringify(args, null, 2);
}

/** The cards waiting on the person, from the raw `pending_elicitations` of Otto's session. */
export function ottoPromptsFromPending(pending: Record<string, unknown>[]): OttoPrompt[] {
  return pending.flatMap((raw): OttoPrompt[] => {
    const elicitationId = text(raw.elicitation_id);
    const params = record(raw.params);
    if (elicitationId === null || params === null) return [];
    const card = record(params.assistant_card);
    if (card === null || card.version !== CARD_VERSION) {
      return [
        {
          elicitationId,
          title: UNCARDED_TITLE,
          action: null,
          project: null,
          fields: [],
          items: [],
          requestedBy: null,
          exactRequest: null,
          message: text(params.message) ?? text(params.content_preview),
        },
      ];
    }
    const action = CARD_ACTIONS.find((known) => known === card.action) ?? null;
    return [
      {
        elicitationId,
        title: text(card.title) ?? UNCARDED_TITLE,
        action,
        project: projectOf(card.project),
        fields: fieldsOf(card.fields),
        items: itemsOf(card.items),
        requestedBy: text(card.requested_by),
        exactRequest: exactRequestOf(card.arguments),
        message: null,
      },
    ];
  });
}
