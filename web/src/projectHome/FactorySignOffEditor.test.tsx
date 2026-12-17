import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { listFactoryShares, updateSignOffs, type FactorySettings } from "@/lib/factoryApi";
import type * as FactoryApiModule from "@/lib/factoryApi";
import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";
import { FactorySignOffEditor } from "./FactorySignOffEditor";

vi.mock("@/lib/factoryApi", async (original) => ({
  ...(await original<typeof FactoryApiModule>()),
  listFactoryShares: vi.fn(),
  updateSignOffs: vi.fn(),
}));
vi.mock("@/lib/identity", async (original) => ({
  ...(await original<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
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
  vi.mocked(authenticatedFetch).mockReset();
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
  vi.stubGlobal("crypto", { getRandomValues: crypto.getRandomValues.bind(crypto) });
  setup(false);
  expect(listFactoryShares).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Edit sign-offs" }));
  expect(screen.getAllByRole("textbox", { name: "Label ID" })).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "Add sign-off" }));
  expect(screen.getAllByRole("textbox", { name: "Label ID" })).toHaveLength(2);
  fireEvent.click(screen.getAllByRole("button", { name: "Remove sign-off" })[1]);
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
it.each([
  {
    status: 400,
    body: { error: { code: "invalid_input", message: "policy changed" } },
    message: "policy changed",
  },
  {
    status: 422,
    body: {
      detail: [{ loc: ["body", "work_rules"], msg: "Keep the sign-off required by feature" }],
    },
    message: "Keep the sign-off required by feature",
  },
])(
  "shows the server's $status save reason and keeps the owner's refused draft",
  async ({ status, body, message }) => {
    setup(true);
    const actual = await vi.importActual<typeof FactoryApiModule>("@/lib/factoryApi");
    vi.mocked(updateSignOffs).mockImplementation(actual.updateSignOffs);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(
      new Response(JSON.stringify(body), {
        status,
        statusText: status === 422 ? "Unprocessable Entity" : "Bad Request",
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Edit sign-offs" }));
    fireEvent.click(screen.getByText("Required sign-offs by ticket kind (owner only)"));
    fireEvent.click(screen.getByRole("checkbox", { name: "Privacy" }));
    fireEvent.click(screen.getByRole("button", { name: "Save sign-offs" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.getByRole("textbox", { name: "Label ID" })).toHaveValue("privacy-ok");
    expect(vi.mocked(updateSignOffs).mock.calls[0][2]?.kinds[0].land?.owner?.requires).toEqual([
      "approved",
      "privacy-ok",
    ]);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByRole("button", { name: "Edit sign-offs" })).toBeEnabled();
  },
);
