// Guards the real Markdown pipeline against near-50K www-style and email-like token stalls.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { expect, it } from "vitest";
import { ProseMarkdown } from "./ChatMarkdown";

it.each([
  ["www-style", `www.example.com/${"a.b-c:".repeat(7497)}`, 5_000],
  ["email-like", `${"a.b-c@".repeat(7498)}example.com`, 10_000],
] as const)(
  "renders a document with a 45K %s token within the parser regression ceiling",
  (_label, token, budget) => {
    const text = `# Example design\n\n${token}`;
    expect(token.length).toBeGreaterThan(44_000);
    expect(text.length).toBeLessThan(50_000);
    const client = new QueryClient();
    // Synchronous rendering excludes viewer loading. These are coarse regression
    // ceilings for parsing and rendering, not measures of UI responsiveness.
    const started = performance.now();
    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <ProseMarkdown allowLongTokens>{text}</ProseMarkdown>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const elapsed = performance.now() - started;
    expect(html).toContain("<h1");
    expect(html).toContain("Example design</h1>");
    expect(new DOMParser().parseFromString(html, "text/html").body.textContent).toContain(token);
    expect(html).not.toContain("plain-text-fallback");
    expect(elapsed).toBeLessThan(budget);
  },
  20_000,
);
