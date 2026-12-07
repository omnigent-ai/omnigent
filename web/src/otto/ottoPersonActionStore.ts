// The "you do it" cards the person already acted on in this browser, so a reload doesn't offer
// the same reply or sign-off again. Kept small; without storage, a card is remembered until reload.
export const PERSON_ACTIONS_STORAGE_KEY = "omnigent:otto-person-actions:v1";
const REMEMBERED_MAX = 200;

let memory: string[] = [];

function read(): string[] {
  try {
    const raw = window.localStorage.getItem(PERSON_ACTIONS_STORAGE_KEY);
    const parsed: unknown = raw === null ? [] : JSON.parse(raw);
    return Array.isArray(parsed) ? parsed.filter((id): id is string => typeof id === "string") : [];
  } catch {
    return memory;
  }
}

/** Whether the person already ran the action on the card with this id. */
export function personActionDone(cardId: string): boolean {
  return read().includes(cardId);
}

export function markPersonActionDone(cardId: string): void {
  const done = [...read().filter((id) => id !== cardId), cardId].slice(-REMEMBERED_MAX);
  memory = done;
  try {
    window.localStorage.setItem(PERSON_ACTIONS_STORAGE_KEY, JSON.stringify(done));
  } catch {
    // The in-memory copy still covers this page.
  }
}
