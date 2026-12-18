// Generic ticket links must open their destination without claiming pull-request status.
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it } from "vitest";
import { SLICE_KEY_PARAM } from "@/lib/routingKey";
import { FactoryTicketOutputLink } from "./FactoryTicketOutputLink";

it("routes a project file output link to the file's project", () => {
  const url = `${window.location.origin}/v1/projects/project/files/file/content`;
  render(<FactoryTicketOutputLink payload={{ type: "link", url }} />);
  expect(screen.getByRole("link")).toHaveAttribute("href", `${url}?${SLICE_KEY_PARAM}=project`);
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
