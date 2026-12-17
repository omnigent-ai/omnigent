import { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { FactoryApprovalAuthorityPicker } from "./FactoryApprovalAuthorityPicker";
import type { FactoryApprovalAuthority } from "@/lib/factoryApi";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("loads member pages only on demand and keeps owner and exact roles explicit", async () => {
  const requests: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      expect(init?.method ?? "GET").toBe("GET");
      requests.push(String(url));
      const next = String(url).includes("after=");
      return new Response(
        JSON.stringify({
          data: next
            ? [{ user_id: "manager@example.test", level: "manager" }]
            : [
                { user_id: "editor@example.test", level: "editor" },
                { user_id: "viewer@example.test", level: "viewer" },
              ],
          next_cursor: next ? null : "editor@example.test",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }),
  );
  function Form() {
    const [active, setActive] = useState(false);
    const [authority, setAuthority] = useState<FactoryApprovalAuthority>({
      owner_included: false,
      member_ids: [],
      project_roles: [],
      actor_kind: "human",
    });
    return (
      <>
        <button type="button" onClick={() => setActive(true)}>
          Open
        </button>
        <button type="button" onClick={() => setActive(false)}>
          Close
        </button>
        <FactoryApprovalAuthorityPicker
          projectId="project"
          authority={authority}
          onChange={setAuthority}
          active={active}
        />
        <output>{JSON.stringify(authority)}</output>
      </>
    );
  }
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Form />
    </QueryClientProvider>,
  );
  expect(requests).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "Open" }));
  fireEvent.click(await screen.findByRole("checkbox", { name: "editor@example.test (editor)" }));
  expect(screen.getByRole("checkbox", { name: /viewer@example.test/ })).toBeDisabled();
  expect(requests).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  expect(screen.queryByRole("button", { name: "Load more members" })).toBeNull();
  expect(screen.queryByRole("checkbox")).toBeNull();
  expect(requests).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "Open" }));
  expect(screen.getByText("Project owner excluded.")).toBeVisible();
  fireEvent.click(screen.getByRole("checkbox", { name: "Include the project owner" }));
  fireEvent.click(screen.getByRole("checkbox", { name: /All current Editors/ }));
  fireEvent.click(screen.getByRole("button", { name: "Load more members" }));
  expect(
    await screen.findByRole("checkbox", { name: "manager@example.test (manager)" }),
  ).toBeVisible();
  await waitFor(() => expect(requests).toHaveLength(2));
  expect(screen.getByRole("status")).toHaveTextContent('"owner_included":true');
  expect(screen.getByRole("status")).toHaveTextContent('"member_ids":["editor@example.test"]');
  expect(screen.getByRole("status")).toHaveTextContent('"project_roles":["editor"]');
});
