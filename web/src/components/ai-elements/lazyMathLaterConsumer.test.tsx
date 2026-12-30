import { render, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { MessageResponse } from "./message";

const mathChunk = vi.hoisted(() => ({ failuresLeft: 1 }));
vi.mock("@streamdown/math", async (importOriginal) => {
  if (mathChunk.failuresLeft-- > 0) throw new Error("math chunk failed to load");
  return importOriginal();
});

it("typesets an earlier message when a later one loads math after a failed try", async () => {
  const first = render(<MessageResponse>{"$$E = mc^2$$"}</MessageResponse>);
  await waitFor(() => expect(mathChunk.failuresLeft).toBe(0));

  render(<MessageResponse>{"$$a^2 + b^2 = c^2$$"}</MessageResponse>);

  await waitFor(() => expect(first.container.querySelector(".katex")).not.toBeNull());
});
