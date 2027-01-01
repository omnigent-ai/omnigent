// Guards ticket output destinations, file previews, and pull request status rendering.
// Generic ticket links must open their destination without claiming pull-request status.
import { act, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import * as factoryApi from "@/lib/factoryApi";
import { FactoryTicketOutputLink } from "./FactoryTicketOutputLink";
import { FactoryTicketPullRequests } from "./FactoryTicketPullRequests";

it("opens a project file output link in the viewer without a routing key", () => {
  const url = `${window.location.origin}/v1/projects/project/files/file/content`;
  render(<FactoryTicketOutputLink payload={{ type: "link", url }} />);
  expect(screen.getByRole("link")).toHaveAttribute(
    "href",
    `${window.location.origin}/projects/project?projectId=project&artifact=file`,
  );
});

it("renders an external link without pull-request labels", () => {
  const url = "https://tracker.example.test/issues/7?view=full#discussion";
  render(<FactoryTicketOutputLink payload={{ type: "link", url }} />);
  const link = screen.getByRole("link", { name: /tracker.example.test/ });
  expect(link).toHaveAttribute("href", url);
  expect(link).toHaveAttribute("target", "_blank");
  expect(link).toHaveAttribute("rel", "noopener noreferrer");
  expect(screen.queryByTestId("pr-status-pills")).toBeNull();
  expect(screen.getByText("External link")).toBeInTheDocument();
  expect(screen.queryByText(/pull request/i)).toBeNull();
});

it.each([
  {
    scenario: "a GHES link omitted from the completed read",
    url: "https://ghe.example.com/org/repo/pull/7",
    data: [],
    label: "Status unavailable",
    color: "text-muted-foreground",
  },
  {
    scenario: "a merged github.com PR",
    url: "https://github.com/example/repo/pull/7",
    data: [
      {
        url: "https://github.com/example/repo/pull/7",
        state: "MERGED" as const,
        is_draft: false,
        merge_state_status: null,
        checks: { failing: 0, pending: 0, total: 0 },
      },
    ],
    label: "Merged",
    color: "text-purple-700",
  },
  {
    scenario: "a GitLab timeout row",
    url: "https://gitlab.example.com/org/repo/-/merge_requests/7",
    data: [
      {
        url: "https://gitlab.example.com/org/repo/-/merge_requests/7",
        availability: "unavailable" as const,
        reason: "timeout" as const,
      },
    ],
    label: "Status unavailable: timed out.",
    color: "text-muted-foreground",
  },
])("renders $scenario after loading", async ({ url, data, label, color }) => {
  let finish!: (value: { data: factoryApi.TicketPullRequestRead[] }) => void;
  const read = vi.spyOn(factoryApi, "getTicketPullRequestStatuses").mockReturnValue(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  client.setQueryData(factoryApi.factoryKeys.ticketPullRequests("project", "ticket"), {
    pages: [{ data: [{ url }], next_cursor: null }],
    pageParams: [null],
  });
  const rendered = render(
    <QueryClientProvider client={client}>
      <FactoryTicketPullRequests projectId="project" ticketId="ticket" />
    </QueryClientProvider>,
  );
  try {
    expect(screen.queryByText("Status unavailable")).toBeNull();
    expect(screen.queryByTestId("pr-status-pills")).toBeNull();
    await act(async () => finish({ data }));
    expect(await screen.findByText(label)).toHaveClass(color);
    if (label === "Status unavailable") {
      expect(screen.getByTestId("pr-status-pills")).toHaveAttribute(
        "title",
        "Factory can't read status for pull requests on ghe.example.com",
      );
    } else {
      expect(screen.queryByText("Status unavailable")).toBeNull();
    }
  } finally {
    rendered.unmount();
    client.clear();
    read.mockRestore();
  }
});

// A saved link or non-image file output names its row with its title.
it("renders a file output as a named file row", () => {
  const payload = { type: "file", file_id: "4".repeat(32), filename: "link", title: "Tracker doc" };
  render(<FactoryTicketOutputLink projectId={"1".repeat(32)} payload={payload} />);
  expect(screen.getByRole("button", { name: "Tracker doc" })).toBeInTheDocument();
});

it("previews an agent image output through the authenticated media component", () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { enabled: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <FactoryTicketOutputLink
        projectId="11111111111111111111111111111111"
        payload={{
          type: "file",
          kind: "artifact",
          file_id: "22222222222222222222222222222222",
          filename: "Capture",
          content_type: "image/png",
        }}
      />
    </QueryClientProvider>,
  );
  expect(screen.getByRole("status")).toHaveTextContent("Loading Capture…");
  expect(queryClient.getQueryCache().getAll()).toHaveLength(1);
  queryClient.clear();
});
