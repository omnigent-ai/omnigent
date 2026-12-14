import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { listFactoryShares, updateSignOffs, type FactorySettings } from "@/lib/factoryApi";
import type * as FactoryApiModule from "@/lib/factoryApi";
import { FactorySignOffEditor } from "./FactorySignOffEditor";

vi.mock("@/lib/factoryApi", async (original) => ({
  ...(await original<typeof FactoryApiModule>()),
  listFactoryShares: vi.fn(),
  updateSignOffs: vi.fn(),
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const settings: FactorySettings = {
  enabled: true,
  mandate: "",
  permission_level: 30,
  stages: { stages: [] },
  sign_offs_fingerprint: "a".repeat(64),
  sign_offs: [
    {
      id: "privacy-ok",
      name: "Privacy",
      givers: { managers: false },
      commit_bound: false,
      required_for_outside_requesters: false,
    },
  ],
  work_rules: {
    format: 1,
    kinds: [
      {
        id: "feature",
        name: "Feature",
        land: { owner: { allowed: true, requires: ["approved"] } },
      },
    ],
  },
};
function setup(owner: boolean) {
  vi.mocked(listFactoryShares).mockResolvedValue({
    data: [{ user_id: "member@example.com", level: "viewer", factory_enabled: false }],
    next_cursor: null,
  });
  vi.mocked(updateSignOffs).mockResolvedValue(settings);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(
    <QueryClientProvider client={client}>
      <FactorySignOffEditor projectId="project" settings={settings} owner={owner} />
    </QueryClientProvider>,
  );
  return client;
}
it("loads members only while editing and saves a Manager's selected named approver without work rules", async () => {
  setup(false);
  expect(listFactoryShares).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Edit sign-offs" }));
  fireEvent.click(await screen.findByRole("checkbox", { name: "member@example.com" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Display name" }), {
    target: { value: "Privacy accepted" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Save sign-offs" }));
  await waitFor(() =>
    expect(updateSignOffs).toHaveBeenCalledWith(
      "project",
      [
        {
          ...settings.sign_offs![0],
          name: "Privacy accepted",
          givers: { managers: false, people: ["member@example.com"] },
        },
      ],
      undefined,
      "a".repeat(64),
    ),
  );
  expect(await screen.findByRole("button", { name: "Edit sign-offs" })).toBeEnabled();
});
it("lets the owner select kind requirements and keeps a refused draft for correction", async () => {
  setup(true);
  vi.mocked(updateSignOffs).mockRejectedValueOnce(new Error("policy changed"));
  fireEvent.click(screen.getByRole("button", { name: "Edit sign-offs" }));
  fireEvent.click(screen.getByText("Required sign-offs by ticket kind (owner only)"));
  fireEvent.click(screen.getByRole("checkbox", { name: "Privacy" }));
  fireEvent.click(screen.getByRole("button", { name: "Save sign-offs" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("policy changed");
  expect(screen.getByRole("textbox", { name: "Label ID" })).toHaveValue("privacy-ok");
  expect(vi.mocked(updateSignOffs).mock.calls[0][2]?.kinds[0].land?.owner?.requires).toEqual([
    "approved",
    "privacy-ok",
  ]);
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.getByRole("button", { name: "Edit sign-offs" })).toBeEnabled();
});
