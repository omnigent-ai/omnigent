export const TICKET_LABEL_MAX_WIDTH_RATIO = 0.6;

/** Largest label prefix that fits in two rows, reserving room for its hidden count. */
export function fitTicketLabels(
  widths: readonly number[],
  availableWidth: number,
  gap: number,
  overflowWidths: readonly number[],
): number {
  if (availableWidth <= 0) return widths.length;
  for (let visible = widths.length; visible >= 0; visible--) {
    const items = widths
      .slice(0, visible)
      .map((width) => Math.min(width, availableWidth * TICKET_LABEL_MAX_WIDTH_RATIO));
    if (visible < widths.length) items.push(overflowWidths[widths.length - visible - 1]);
    let rows = 1;
    let used = 0;
    for (const width of items) {
      const next = Math.min(width, availableWidth);
      if (used > 0 && used + gap + next > availableWidth) {
        rows++;
        used = next;
      } else {
        used += (used > 0 ? gap : 0) + next;
      }
    }
    if (rows <= 2) return visible;
  }
  return 0;
}
