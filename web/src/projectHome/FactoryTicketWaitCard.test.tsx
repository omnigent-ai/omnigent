// Recorded waits are display-only: ticket references navigate through the safe short-link route.
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { expect, it } from "vitest";
import { FactoryTicketWaitCard, recordedTicketWait } from "./FactoryTicketWaitCard";

const PROJECT_ID = "project with spaces";

function WaitCard({ waiting }: { waiting?: string }) {
  return (
    <MemoryRouter>
      <FactoryTicketWaitCard
        projectId={PROJECT_ID}
        labels={waiting === undefined ? [] : [{ key: "waiting", value: waiting }]}
      />
    </MemoryRouter>
  );
}

it.each(["  until T-55 and T-46 / #17264 merge  ", "\n until T-55 and T-46 / #17264 merge\n"])(
  "shows trimmed recorded wait text with every named ticket reference navigable",
  (waiting) => {
    render(<WaitCard waiting={waiting} />);

    const card = screen.getByRole("region", { name: "Recorded wait" });
    expect(within(card).getByRole("link", { name: "T-55" }).parentElement?.textContent).toBe(
      "until T-55 and T-46 / #17264 merge",
    );
    expect(
      within(card)
        .getAllByRole("link")
        .map((link) => [link.textContent, link.getAttribute("href")]),
    ).toEqual([
      ["T-55", "/projects/project%20with%20spaces/T-55"],
      ["T-46", "/projects/project%20with%20spaces/T-46"],
    ]);
    expect(within(card).queryByRole("link", { name: "#17264" })).toBeNull();
    expect(card).toHaveTextContent("Waiting: until T-55");
    expect(within(card).queryByRole("button")).toBeNull();
  },
);

it("updates and removes the card with the recorded wait", () => {
  const view = render(<WaitCard waiting="Waiting for T-7" />);
  expect(screen.getByRole("region", { name: "Recorded wait" })).toHaveTextContent("T-7");

  view.rerender(<WaitCard waiting="Capacity queue" />);
  expect(screen.getByRole("region", { name: "Recorded wait" })).toHaveTextContent("Capacity queue");
  expect(screen.queryByRole("link")).toBeNull();

  view.rerender(<WaitCard waiting="  " />);
  expect(screen.queryByRole("region", { name: "Recorded wait" })).toBeNull();
  view.rerender(<WaitCard />);
  expect(screen.queryByRole("region", { name: "Recorded wait" })).toBeNull();
});

it("reads only the waiting label", () => {
  expect(
    recordedTicketWait([
      { key: "kind", value: "blocked" },
      { key: "needs-human", value: "Choose an owner" },
    ]),
  ).toBeNull();
});

it.each(["t-5", "T-0", "T-012", "T-1234567890123456", "ABT-5"])(
  "leaves invalid ticket reference %s as recorded text",
  (reference) => {
    render(<WaitCard waiting={`Waiting for ${reference}`} />);
    expect(screen.getByRole("region", { name: "Recorded wait" })).toHaveTextContent(reference);
    expect(screen.queryByRole("link")).toBeNull();
  },
);

it.each([
  "Waiting for T-7\nThen T-8 can start",
  `${"Waiting for the dependent work to finish. ".repeat(5)}See T-8`,
])("folds a long wait and keeps the full text and ticket links available", (waiting) => {
  const view = render(<WaitCard waiting={waiting} />);
  const card = screen.getByRole("region", { name: "Recorded wait" });
  const showMore = within(card).getByRole("button", { name: "Show more" });
  expect(showMore).toHaveAttribute("aria-expanded", "false");
  expect(within(card).queryByRole("link", { name: "T-8" })).toBeNull();
  fireEvent.click(showMore);
  expect(within(card).getByRole("link", { name: "T-8" })).toHaveAttribute(
    "href",
    "/projects/project%20with%20spaces/T-8",
  );
  expect(document.getElementById(showMore.getAttribute("aria-controls")!)?.textContent).toBe(
    `Waiting: ${waiting}`,
  );
  fireEvent.click(within(card).getByRole("button", { name: "Show less" }));
  expect(within(card).queryByRole("link", { name: "T-8" })).toBeNull();
  fireEvent.click(within(card).getByRole("button", { name: "Show more" }));
  view.rerender(<WaitCard waiting={`${waiting} updated`} />);
  expect(within(card).getByRole("button", { name: "Show more" })).toHaveAttribute(
    "aria-expanded",
    "false",
  );
});

it.each([
  ["x".repeat(240), "x".repeat(120)],
  [`${"x".repeat(150)} done`, "x".repeat(150)],
  [`T-7 ${"x".repeat(111)} T-1234567890/${"x".repeat(60)}`, `T-7 ${"x".repeat(111)} T-12`],
  [`T-7 ${"x".repeat(113)} T-123456789012345 more`, `T-7 ${"x".repeat(113)} T-123456789012345`],
])("caps previews without linking partial ticket references", (waiting, preview) => {
  render(<WaitCard waiting={waiting} />);
  const card = screen.getByRole("region", { name: "Recorded wait" });
  const showMore = within(card).getByRole("button", { name: "Show more" });
  const content = document.getElementById(showMore.getAttribute("aria-controls")!)!;
  expect(content.textContent).toBe(`Waiting: ${preview}…`);
  expect(preview.length).toBeLessThanOrEqual(160);
  for (const link of within(content).queryAllByRole("link")) {
    expect(waiting).toMatch(new RegExp(`\\b${link.textContent}\\b`));
  }
  fireEvent.click(showMore);
  expect(content.textContent).toBe(`Waiting: ${waiting}`);
});
