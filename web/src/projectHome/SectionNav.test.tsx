import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { FileTextIcon } from "lucide-react";
import { afterEach, expect, it } from "vitest";
import { SectionNavLayout, useSelectedSection } from "./SectionNav";
import { SummarySectionHeader } from "./SummarySectionHeader";

const items = [
  { key: "first", label: "First", icon: FileTextIcon },
  { key: "second", label: "Second", icon: FileTextIcon },
];
function Example() {
  const selected = useSelectedSection(items.map((item) => item.key));
  const navigate = useNavigate();
  const location = useLocation();
  return (
    <>
      <SectionNavLayout label="Sections" items={items} selected={selected}>
        <h2>{selected} content</h2>
      </SectionNavLayout>
      <button type="button" onClick={() => navigate(-1)}>
        Back
      </button>
      <output aria-label="Location">{location.search}</output>
    </>
  );
}
afterEach(cleanup);

it("replaces content, preserves other query parameters and follows Back", async () => {
  render(
    <MemoryRouter initialEntries={["/?tab=rules&panel=files"]}>
      <Example />
    </MemoryRouter>,
  );
  expect(screen.getByRole("heading")).toHaveTextContent("first content");
  await userEvent.click(screen.getByRole("link", { name: "Second" }));
  expect(screen.getByRole("heading")).toHaveTextContent("second content");
  expect(screen.getByRole("link", { name: "Second" })).toHaveAttribute("aria-current", "page");
  expect(screen.getByLabelText("Location")).toHaveTextContent(
    "tab=rules&panel=files&section=second",
  );
  await userEvent.click(screen.getByRole("button", { name: "Back" }));
  expect(screen.getByRole("heading")).toHaveTextContent("first content");
});

// Guards the fixed header: a section's title stays above the scrolling body; inline ones scroll.
it("puts a section's title in the fixed header and keeps inline titles in the body", () => {
  render(
    <MemoryRouter>
      <SectionNavLayout label="Sections" items={items} selected="first" testId="sections">
        <SummarySectionHeader title="Section title" />
        <SummarySectionHeader title="Role title" inline />
      </SectionNavLayout>
    </MemoryRouter>,
  );
  const header = screen.getByTestId("sections-header");
  const body = screen.getByTestId("sections-content");
  const title = screen.getByRole("heading", { name: "Section title" });
  expect(header).toContainElement(title);
  expect(body).not.toContainElement(title);
  expect(body).toContainElement(screen.getByRole("heading", { name: "Role title" }));
});

it("falls back to the first available section for an unknown or unavailable section", () => {
  render(
    <MemoryRouter initialEntries={["/?section=missing"]}>
      <Example />
    </MemoryRouter>,
  );
  expect(screen.getByRole("link", { name: "First" })).toHaveAttribute("aria-current", "page");
  expect(screen.getByRole("heading")).toHaveTextContent("first content");
});
