import { describe, expect, it } from "vitest";
import {
  appendTicketMedia,
  FACTORY_MEDIA_MAX_BYTES,
  ticketMediaError,
  ticketMediaMarkdown,
  ticketMediaReferences,
  ticketMediaEditorText,
  replaceTicketMediaText,
  removeTicketMedia,
  ticketMediaDocuments,
} from "./factoryTicketMediaFormat";

const project = "a".repeat(32),
  fileId = "b".repeat(32);
const url = `/v1/projects/${project}/files/${fileId}/content`;

describe("Factory ticket media", () => {
  it.each([
    ["shot.png", "image/png", null],
    ["clip.mp4", "video/mp4", null],
    ["clip.mov", "", null],
    ["clip.webm", "application/octet-stream", null],
    ["clip.mp4", "text/html", "supported image or video"],
    ["archive.zip", "application/zip", "supported image or video"],
  ])("validates %s (%s) without changing chat attachments", (name, type, error) => {
    const result = ticketMediaError(new File(["bytes"], name!, { type: type! }));
    if (error) expect(result).toContain(error);
    else expect(result).toBeNull();
  });
  it("bounds empty and oversized media before upload", () => {
    expect(ticketMediaError(new File([], "shot.png", { type: "image/png" }))).toContain("Empty");
    const clip = new File(["bytes"], "clip.mp4", { type: "video/mp4" });
    Object.defineProperty(clip, "size", { value: FACTORY_MEDIA_MAX_BYTES + 1 });
    expect(ticketMediaError(clip)).toContain("50 MB");
  });
  it("keeps ordered links, escaped labels and text while leaving code and other projects alone", () => {
    const markdown = ticketMediaMarkdown("shot[1]\\.png", url);
    expect(markdown).toBe(`![shot 1  .png](${url})`);
    const text = appendTicketMedia("Context", markdown);
    expect(text).toBe(`Context\n\n${markdown}`);
    expect(ticketMediaEditorText(text, project)).toBe("Context");
    expect(replaceTicketMediaText(text, "Edited context", project)).toBe(
      `Edited context\n\n${markdown}`,
    );
    expect(replaceTicketMediaText("Context", "Blank lines\n", project)).toBe("Blank lines\n");
    expect(ticketMediaReferences(text, project)).toEqual([
      { start: 9, end: text.length, fileId, alt: "shot 1  .png" },
    ]);
    expect(
      ticketMediaReferences(`\`${markdown}\`\n\n\`\`\`md\n${markdown}\n\`\`\``, project),
    ).toEqual([]);
    expect(ticketMediaReferences(markdown, "c".repeat(32))).toEqual([]);
    expect(ticketMediaReferences(`![other](https://example.test${url})`, project)).toEqual([]);
    expect(ticketMediaReferences(`![other](${url}?url=https://example.test)`, project)).toEqual([]);
    for (const prose of ["hello ", "hello world\n", "\n", "hello\n\n\n\n", "   "]) {
      const attached = appendTicketMedia(prose, markdown);
      expect(ticketMediaEditorText(attached, project)).toBe(prose);
      const changed = replaceTicketMediaText(attached, prose + "more ", project);
      expect(ticketMediaEditorText(changed, project)).toBe(prose + "more ");
    }
    for (const prose of ["```", "```ts\nconst value = 1;", "~~~md\nwork in progress"]) {
      expect(ticketMediaEditorText(appendTicketMedia(prose, markdown), project)).toBe(prose);
      const unfinished = replaceTicketMediaText(text, prose, project);
      expect(ticketMediaEditorText(unfinished, project)).toBe(prose);
      expect(ticketMediaReferences(unfinished, project).map((ref) => ref.alt)).toEqual([
        "shot 1  .png",
      ]);
      expect(ticketMediaDocuments(unfinished, project)).toEqual([prose, markdown]);
      const another = appendTicketMedia(unfinished, markdown);
      expect(ticketMediaEditorText(another, project)).toBe(prose);
      expect(ticketMediaReferences(another, project)).toHaveLength(2);
      expect(removeTicketMedia(unfinished, project, fileId, 0)).toBe(prose);
      const completed = prose + "\n" + (prose.startsWith("~") ? "~~~" : "```");
      const finished = replaceTicketMediaText(unfinished, completed, project);
      expect(finished).toBe(appendTicketMedia(completed, markdown));
      expect(ticketMediaEditorText(finished, project)).toBe(completed);
      expect(ticketMediaReferences(finished, project)).toHaveLength(1);
    }
    expect(
      removeTicketMedia(`First paragraph.\n\n${markdown} Second paragraph.`, project, fileId, 0),
    ).toBe("First paragraph.\n\n Second paragraph.");
    const inline = `See ${markdown} here.\n\nAfterward.`;
    expect(ticketMediaEditorText(inline, project)).toBe(inline);
    expect(replaceTicketMediaText(inline, inline + " ", project)).toBe(inline + " ");
    const mixed = appendTicketMedia(inline, markdown);
    expect(ticketMediaEditorText(mixed, project)).toBe(inline);
    expect(replaceTicketMediaText(mixed, inline + "!", project)).toBe(
      appendTicketMedia(inline + "!", markdown),
    );
    const code = `\`${markdown}\`\n\n\`\`\`md\n${markdown}\n\`\`\``;
    expect(removeTicketMedia(appendTicketMedia(code, markdown), project, fileId, 0)).toBe(code);
    const second = ticketMediaMarkdown("second.png", url);
    const repeated = appendTicketMedia(appendTicketMedia("Keep", markdown), second);
    expect(removeTicketMedia(repeated, project, fileId, 1)).toBe(
      appendTicketMedia("Keep", markdown),
    );
    expect(removeTicketMedia(inline, project, fileId, 0)).toBe("See  here.\n\nAfterward.");
  });
});
