import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Host } from "@/hooks/useHosts";
import type * as Identity from "@/lib/identity";
import { authenticatedFetch } from "@/lib/identity";
import { ForgetHostsDialog } from "./ForgetHostsDialog";

vi.mock("@/lib/identity", async (original) => ({
  ...(await original<typeof Identity>()),
  authenticatedFetch: vi.fn(),
}));

const fetchMock = vi.mocked(authenticatedFetch);
const HOSTS = ["old-vm", "old-laptop", "spare"].map((name): Host => ({
  host_id: `id-${name}`,
  name,
  owner: "me",
  status: "offline",
}));

function renderDialog() {
  const client = new QueryClient();
  client.setQueryData(["hosts", { includeSandbox: true }], HOSTS);
  const onClose = vi.fn();
  const dialog = (hosts: Host[]) => (
    <QueryClientProvider client={client}>
      <ForgetHostsDialog hosts={hosts} onClose={onClose} />
    </QueryClientProvider>
  );
  const { rerender } = render(dialog(HOSTS));
  const cached = () =>
    client.getQueryData<Host[]>(["hosts", { includeSandbox: true }])?.map((host) => host.name);
  return { onClose, cached, setHosts: (hosts: Host[]) => rerender(dialog(hosts)) };
}

beforeEach(() => {
  fetchMock.mockReset();
});
afterEach(cleanup);

it("forgets only the picked hosts and closes", async () => {
  // A host already forgotten elsewhere counts as forgotten.
  fetchMock
    .mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(
      Response.json({ error: { code: "not_found", message: "host not found" } }, { status: 404 }),
    );
  const { onClose, cached } = renderDialog();
  expect(screen.getByRole("button", { name: "Forget host" })).toBeDisabled();

  fireEvent.click(screen.getByRole("checkbox", { name: "old-vm" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "old-laptop" }));
  fireEvent.click(screen.getByRole("button", { name: "Forget 2 hosts" }));

  await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
  expect(fetchMock.mock.calls.map(([url, init]) => [init?.method, url])).toEqual([
    ["DELETE", "/v1/hosts/id-old-vm"],
    ["DELETE", "/v1/hosts/id-old-laptop"],
  ]);
  expect(cached()).toEqual(["spare"]);
});

it("says which host was refused and why, and which was forgotten", async () => {
  const reason = 'Automations use this host: "Nightly triage".';
  fetchMock
    .mockResolvedValueOnce(
      Response.json({ error: { code: "conflict", message: reason } }, { status: 409 }),
    )
    .mockResolvedValueOnce(new Response(null, { status: 204 }));
  const { onClose, cached } = renderDialog();

  fireEvent.click(screen.getByRole("checkbox", { name: "old-vm" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "spare" }));
  fireEvent.click(screen.getByRole("button", { name: "Forget 2 hosts" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(reason);
  expect(screen.getByRole("checkbox", { name: "old-vm" })).toHaveAccessibleDescription(reason);
  const spare = screen.getByRole("checkbox", { name: "spare" });
  expect(spare).toBeDisabled();
  expect(spare).toHaveAccessibleDescription("Forgotten");
  expect(screen.getByRole("button", { name: "Forget host" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Done" })).toBeEnabled();
  expect(onClose).not.toHaveBeenCalled();
  expect(cached()).toEqual(["old-vm", "old-laptop"]);
});

it("drops a reconnected host from the selection, even once it is offline again", async () => {
  fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
  const { onClose, setHosts } = renderDialog();
  fireEvent.click(screen.getByRole("checkbox", { name: "old-vm" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "spare" }));

  setHosts(HOSTS.slice(1));
  const reconnected = screen.getByRole("checkbox", { name: "old-vm" });
  expect(reconnected).toBeDisabled();
  expect(reconnected).toHaveAccessibleDescription("No longer available");
  setHosts(HOSTS);
  expect(reconnected).toBeEnabled();
  expect(reconnected).not.toBeChecked();
  fireEvent.click(screen.getByRole("button", { name: "Forget host" }));

  await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
  expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/v1/hosts/id-spare"]);
});

it("reports a rate limit instead of forgetting the host later", async () => {
  fetchMock.mockResolvedValue(new Response(null, { status: 429 }));
  renderDialog();
  fireEvent.click(screen.getByRole("checkbox", { name: "old-vm" }));
  fireEvent.click(screen.getByRole("button", { name: "Forget host" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("Try again");
  expect(fetchMock).toHaveBeenCalledOnce();
  expect(fetchMock.mock.calls[0][1]).not.toHaveProperty("retryRateLimited");
});

it("fails at once while the browser is disconnected", async () => {
  onlineManager.setOnline(false);
  try {
    fetchMock.mockRejectedValue(new TypeError("Failed to fetch"));
    const { onClose } = renderDialog();
    fireEvent.click(screen.getByRole("checkbox", { name: "old-vm" }));
    fireEvent.click(screen.getByRole("button", { name: "Forget host" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't reach the server");
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
    expect(onClose).not.toHaveBeenCalled();
  } finally {
    onlineManager.setOnline(true);
  }
});
