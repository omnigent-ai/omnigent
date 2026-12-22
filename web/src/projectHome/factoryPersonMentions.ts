import type { IdentityPage } from "@/lib/factoryApi";
import type { PersonMentionForm, RoleMentionForm } from "@/lib/mentionPills";
import { apiRoleId } from "./factoryTicketLabels";

/** Exact roster forms; the shared matcher leaves ambiguous or retired names plain. */
export function identityRoleMentions(page: IdentityPage | undefined): RoleMentionForm[] {
  if (!page || page.next_cursor || page.data.some((role) => !role.name || role.name.length > 320))
    return [];
  return page.data.map((role) => ({
    form: role.name,
    label: role.name,
    roleId: role.retired ? null : apiRoleId(role.id),
  }));
}

/** Valid resolved person forms from an event payload. */
export function payloadPersonMentions(payload: Record<string, unknown>): PersonMentionForm[] {
  const raw = payload.person_mentions;
  if (!Array.isArray(raw)) return [];
  const seen = new Set<string>();
  return raw.filter((entry): entry is PersonMentionForm => {
    if (typeof entry !== "object" || entry === null) return false;
    const { form, label } = entry as Partial<PersonMentionForm>;
    if (
      typeof form !== "string" ||
      typeof label !== "string" ||
      !form ||
      !label ||
      form.length > 320 ||
      label.length > 320
    )
      return false;
    const key = form.toLowerCase();
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}
