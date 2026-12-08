import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";
import { OttoPermissionPicker } from "./OttoPermissionPicker";
import { renderWithOtto } from "./testUtils";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

const json = (body: unknown) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });

afterEach(() => vi.mocked(authenticatedFetch).mockReset());

describe("Otto's permission picker", () => {
  it("shows the person's pick and saves a new one for Otto's own session", async () => {
    const patches: unknown[] = [];
    vi.mocked(authenticatedFetch).mockImplementation(async (url, init) => {
      if (String(url) === "/v1/assistant/permission-mode" && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as { mode: string };
        patches.push(body);
        return json(body);
      }
      if (String(url) === "/v1/assistant/permission-mode") return json({ mode: "default" });
      return json({});
    });
    renderWithOtto(<OttoPermissionPicker />);

    const chip = await screen.findByRole("button", { name: "Permission mode: Ask" });
    await waitFor(() => expect(chip).toBeEnabled());
    fireEvent.pointerDown(chip, { button: 0 });
    fireEvent.click(screen.getByTestId("otto-permission-option-auto"));

    await waitFor(() => expect(patches).toEqual([{ mode: "auto" }]));
    expect(await screen.findByRole("button", { name: "Permission mode: Auto" })).toBeEnabled();
  });
});
