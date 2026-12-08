// How an approval prompt reads to the person: what they approve, in plain words, without the
// internal name of the policy that asked. Matches the server's Needs-you titles.

/** The built-in policy that asks before an agent creates or changes an automation. */
export const SCHEDULED_TASK_POLICY = "__ask_on_scheduled_task_change";
const NEW_AUTOMATION = /Agent wants to create scheduled task (['"])(.+?)\1\./;

/** Built-in policies are named with a leading `__`; no person wrote them. */
export function isBuiltInPolicyName(policyName: string): boolean {
  return policyName.startsWith("__");
}

/** *message* without the asking policy's name in front, as the policy engine writes it. */
export function withoutPolicyPrefix(message: string, policyName: string): string {
  const prefix = `${policyName}: `;
  return policyName !== "" && message.startsWith(prefix) ? message.slice(prefix.length) : message;
}

/** A plain heading for a built-in policy's prompt, or null when the card's usual one fits. */
export function approvalHeading(policyName: string, message: string): string | null {
  if (policyName !== SCHEDULED_TASK_POLICY || !message.includes("Agent wants to")) return null;
  const created = NEW_AUTOMATION.exec(message);
  if (created) return `Approve a new automation: ${created[2]}`;
  if (message.includes("Agent wants to set a reminder")) return "Approve a reminder";
  return "Approve a change to an automation";
}
