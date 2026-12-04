import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createSpaceFromTemplate, getSpaceTemplate } from "@/spaces/api/spaceApi";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";
import { SpaceTemplatePage } from "./SpaceTemplatePage";
import { spaceFixture, renderWithSpaces } from "./testUtils";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  createSpaceFromTemplate: vi.fn(),
  getSpaceTemplate: vi.fn(),
}));

afterEach(() => vi.clearAllMocks());

const SUMMARY = {
  id: "tpl-1",
  name: "Onboarding course",
  owner_email: "alice@example.com",
  capabilities: ["data.read"],
  collections: ["lessons"],
  default_records: { lessons: 2 },
  guide: null,
};

describe("a template's link", () => {
  it("shows the template and makes the viewer's own space from it", async () => {
    vi.mocked(getSpaceTemplate).mockResolvedValue(SUMMARY);
    vi.mocked(createSpaceFromTemplate).mockResolvedValue(spaceFixture({ id: "mine" }));
    renderWithSpaces(<SpaceTemplatePage />, {
      path: "/space/template/tpl-1",
      route: "/space/template/:templateId",
    });

    expect(await screen.findByRole("heading", { name: "Onboarding course" })).toBeInTheDocument();
    expect(screen.getByText("Template from alice@example.com")).toBeInTheDocument();
    expect(screen.getByText("lessons: 2 records")).toBeInTheDocument();
    expect(getSpaceTemplate).toHaveBeenCalledWith("tpl-1", expect.anything());
    fireEvent.click(screen.getByRole("button", { name: "Use this template" }));

    await waitFor(() => expect(createSpaceFromTemplate).toHaveBeenCalledWith("tpl-1"));
    await waitFor(() =>
      expect(screen.getByRole("status", { name: "location" })).toHaveTextContent("/space/mine"),
    );
  });

  it("says when the template can't be opened", async () => {
    vi.mocked(getSpaceTemplate).mockRejectedValue(new Error("Template not found"));
    renderWithSpaces(<SpaceTemplatePage />, {
      path: "/space/template/nope",
      route: "/space/template/:templateId",
    });

    expect(await screen.findByText(/Template not found/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Use this template" })).toBeNull();
  });
});
