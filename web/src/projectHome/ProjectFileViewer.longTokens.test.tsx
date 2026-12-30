// Guards readable long-token project previews without losing parser safety limits.
import { screen, waitFor } from "@testing-library/react";
import { expect, it } from "vitest";
import { FilePathAwareMessageResponse, ProseMarkdown } from "@/components/blocks/ChatMarkdown";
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

it.each([
  ["www-style", `www.example.com/${"a.b-c:".repeat(7497)}`, 5_000],
  ["email-like", `${"a.b-c@".repeat(7498)}example.com`, 10_000],
] as const)(
  "renders a project document with a 45K %s token promptly",
  async (_label, token, budget) => {
    const state = await serve("alice@example.com");
    state.content = `# Example design\n\n${token}`;
    state.file.bytes = state.content.length;
    expect(token.length).toBeGreaterThan(44_000);
    expect(state.file.bytes).toBeLessThan(50_000);
    const started = performance.now();
    mount();
    const heading = await screen.findByRole(
      "heading",
      { name: "Example design" },
      { timeout: budget },
    );
    const elapsed = performance.now() - started;
    expect(heading).toBeVisible();
    expect(elapsed).toBeLessThan(budget);
  },
  20_000,
);

it.each([
  ["math beside a long token", `${longToken}\n\n$$x$$`],
  ["normalized math beside a long token", `${longToken}\n\n\\(x\\)`],
  ["delimiter flood beside a long token", `${longToken}\n\n${"*x ".repeat(2001)}`],
  [
    "201 link tails beside a long token",
    `${longToken}\n\n${"[x](https://example.com) ".repeat(201)}`,
  ],
  ["over 50K with a long token", `${longToken}\n\n${"word ".repeat(10001)}`],
])("keeps project fallback for %s", async (_label, tail) => {
  const state = await serve("alice@example.com");
  state.content = documentText + tail;
  mount();
  await waitFor(() =>
    expect(window.document.querySelector(".plain-text-fallback")).toHaveTextContent(
      "# Example design",
    ),
  );
  expect(screen.queryByRole("heading", { name: "Example design" })).toBeNull();
});

it.each(["TicketMarkdown", "TicketMarkdown with projectId", "ProseMarkdown", "ChatMarkdown"])(
  "keeps the long-token guard by default in %s",
  async (renderer) => {
    await serve("alice@example.com");
    const text = documentText + `https://example.com/${longToken}`;
    mount(
      renderer.startsWith("TicketMarkdown") ? (
        <TicketMarkdown projectId={renderer.endsWith("projectId") ? "project" : undefined}>
          {text}
        </TicketMarkdown>
      ) : renderer === "ProseMarkdown" ? (
        <ProseMarkdown>{text}</ProseMarkdown>
      ) : (
        <FilePathAwareMessageResponse>{text}</FilePathAwareMessageResponse>
      ),
    );
    expect(window.document.querySelector(".plain-text-fallback")).toHaveTextContent(
      "# Example design",
    );
    expect(screen.queryByRole("heading", { name: "Example design" })).toBeNull();
  },
);
