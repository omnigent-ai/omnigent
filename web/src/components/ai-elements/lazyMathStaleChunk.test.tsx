import { render, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { MessageResponse } from "./message";

const reloadAfterChunkError = vi.hoisted(() => vi.fn(() => true));
vi.mock("@/lib/chunkLoadRecovery", () => ({
  isChunkLoadError: () => true,
  reloadAfterChunkError,
}));
vi.mock("@streamdown/math", () => {
  throw new TypeError("Failed to fetch dynamically imported module: /assets/math.js");
});

it("reloads through chunk recovery when the math chunk is gone while online", async () => {
  render(<MessageResponse>{"$$E = mc^2$$"}</MessageResponse>);

  await waitFor(() => expect(reloadAfterChunkError).toHaveBeenCalled());
});
