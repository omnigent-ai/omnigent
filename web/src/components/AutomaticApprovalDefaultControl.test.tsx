// Guards the Settings switch for the automatic approval default: save, failure, and retry.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { toast } from "sonner";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { authenticatedFetch } from "@/lib/identity";
import { AutomaticApprovalDefaultControl } from "./AutomaticApprovalDefaultControl";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => "alice" }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

let client: QueryClient;

function renderControl() {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, automatic_approval_default: true }}>
          {children}
        </CapabilitiesProvider>
      </QueryClientProvider>
    </MemoryRouter>
  );
  return render(<AutomaticApprovalDefaultControl />, { wrapper });
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status });
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
});

afterEach(() => {
  cleanup();
  client.clear();
  vi.clearAllMocks();
});

it("turns the saved default on", async () => {
  vi.mocked(authenticatedFetch)
    .mockResolvedValueOnce(json({ enabled: false }))
    .mockResolvedValueOnce(json({ enabled: true }));
  renderControl();
  const toggle = await screen.findByTestId("automatic-approval-default-toggle");
  await waitFor(() => expect(toggle).toBeEnabled());
  expect(toggle).toHaveAttribute("aria-checked", "false");

  fireEvent.click(toggle);

  await waitFor(() => expect(toggle).toBeEnabled());
  expect(toggle).toHaveAttribute("aria-checked", "true");
  expect(vi.mocked(authenticatedFetch)).toHaveBeenLastCalledWith(
    "/v1/settings/automatic-approval",
    expect.objectContaining({ method: "PUT", body: JSON.stringify({ enabled: true }) }),
  );
});

it("reverts and reports a failed save", async () => {
  vi.mocked(authenticatedFetch)
    .mockResolvedValueOnce(json({ enabled: true }))
    .mockResolvedValueOnce(json({ error: { message: "nope" } }, 500))
    .mockResolvedValueOnce(json({ enabled: true }));
  renderControl();
  const toggle = await screen.findByTestId("automatic-approval-default-toggle");
  await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "true"));

  fireEvent.click(toggle);

  await waitFor(() => expect(toast.error).toHaveBeenCalled());
  await waitFor(() => expect(toggle).toBeEnabled());
  expect(toggle).toHaveAttribute("aria-checked", "true");
});

it("offers a retry when the setting can't load", async () => {
  vi.mocked(authenticatedFetch)
    .mockResolvedValueOnce(json({}, 500))
    .mockResolvedValueOnce(json({ enabled: true }));
  renderControl();

  fireEvent.click(await screen.findByTestId("automatic-approval-default-retry"));

  const toggle = screen.getByTestId("automatic-approval-default-toggle");
  await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "true"));
  expect(toggle).toBeEnabled();
});

it("stays usable when a later reread fails", async () => {
  vi.mocked(authenticatedFetch)
    .mockResolvedValueOnce(json({ enabled: true }))
    .mockResolvedValueOnce(json({}, 500));
  renderControl();
  const toggle = await screen.findByTestId("automatic-approval-default-toggle");
  await waitFor(() => expect(toggle).toBeEnabled());

  await client.refetchQueries();

  expect(toggle).toBeEnabled();
  expect(toggle).toHaveAttribute("aria-checked", "true");
  expect(screen.queryByTestId("automatic-approval-default-retry")).toBeNull();
});
