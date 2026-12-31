import { act, render, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { MessageResponse } from "./message";
import { Reasoning, ReasoningContent } from "./reasoning";

// The first import of the math chunk fails, like a fetch made while offline.
const mathChunk = vi.hoisted(() => ({ failuresLeft: 1, attempts: 0 }));
vi.mock("@streamdown/math", async (importOriginal) => {
  mathChunk.attempts += 1;
  if (mathChunk.failuresLeft-- > 0) throw new Error("math chunk failed to load");
  return importOriginal();
});

it("typesets settled math once its chunk loads after a failed first try", async () => {
  const source = "Energy:\n\n$$E = mc^2$$";
  const { container } = render(
    <>
      <div data-testid="chat">
        <MessageResponse>{source}</MessageResponse>
      </div>
      <div data-testid="reasoning">
        <Reasoning open>
          <ReasoningContent>{source}</ReasoningContent>
        </Reasoning>
      </div>
    </>,
  );

  // The failed load leaves the text readable, and nothing retries by itself.
  await waitFor(() => expect(mathChunk.attempts).toBe(1));
  await act(async () => {});
  expect(container.querySelector(".katex")).toBeNull();
  expect(container.textContent).toContain("E = mc^2");

  // Reconnecting retries the load. The source never changes, so both mounted
  // consumers must pick the plugin up from the load alone.
  act(() => {
    window.dispatchEvent(new Event("online"));
  });
  await waitFor(() => {
    expect(container.querySelector('[data-testid="chat"] .katex')).not.toBeNull();
    expect(container.querySelector('[data-testid="reasoning"] .katex')).not.toBeNull();
  });
  expect(mathChunk.attempts).toBe(2);
});
