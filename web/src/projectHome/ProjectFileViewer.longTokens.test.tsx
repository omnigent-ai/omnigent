// Guards project long-token opt-in, normalize-before-guard ordering, and ticket defaults.
import { screen, waitFor } from "@testing-library/react";
import { expect, it } from "vitest";
import { TicketMarkdown } from "./FactoryTicketMarkdown";
import { mount, serve } from "./projectFileViewerTestUtils";

const longToken = "a".repeat(6000);
const documentText = `# Example design

| Component | Decision |
| --- | --- |
| Preview | Render Markdown |

See the [design guide](https://example.com/design).

${"Keep original document bytes and render readable previews.\n\n".repeat(150)}`;

it.each([
  ["bare URL", `https://example.com/${longToken}`],
  ["table cell", `| Payload |\n| --- |\n| ${longToken} |`],
])("renders a project document with a long %s", async (_label, tail) => {
  const state = await serve("alice@example.com");
  state.content = documentText + tail;
  state.file.bytes = state.content.length;
  expect(state.file.bytes).toBeGreaterThan(14_000);
  expect(state.file.bytes).toBeLessThan(17_000);
  mount();
  expect(await screen.findByRole("heading", { name: "Example design" })).toBeVisible();
  expect(screen.getAllByRole("table").length).toBe(tail.startsWith("|") ? 2 : 1);
  expect(screen.getByRole("link", { name: "design guide" })).toHaveAttribute(
    "href",
    "https://example.com/design",
  );
  if (tail.startsWith("|")) expect(screen.getByRole("cell", { name: longToken })).toBeVisible();
  else expect(screen.getByRole("link", { name: tail })).toHaveAttribute("href", tail);
});

it("keeps project fallback for normalized math beside a long token", async () => {
  const state = await serve("alice@example.com");
  state.content = documentText + `${longToken}\n\n\\(x\\)`;
  mount();
  await waitFor(() =>
    expect(window.document.querySelector(".plain-text-fallback")).toHaveTextContent(
      "# Example design",
    ),
  );
  expect(screen.queryByRole("heading", { name: "Example design" })).toBeNull();
});

it("keeps the long-token guard by default in TicketMarkdown", async () => {
  await serve("alice@example.com");
  const text = documentText + `https://example.com/${longToken}`;
  mount(<TicketMarkdown>{text}</TicketMarkdown>);
  expect(window.document.querySelector(".plain-text-fallback")).toHaveTextContent(
    "# Example design",
  );
  expect(screen.queryByRole("heading", { name: "Example design" })).toBeNull();
});
