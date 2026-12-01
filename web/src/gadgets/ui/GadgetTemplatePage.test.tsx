import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createGadgetFromTemplate, getGadgetTemplate } from "@/gadgets/api/gadgetApi";
import type * as GadgetApiModule from "@/gadgets/api/gadgetApi";
import { GadgetTemplatePage } from "./GadgetTemplatePage";
import { gadgetFixture, renderWithGadgets } from "./testUtils";

vi.mock("@/gadgets/api/gadgetApi", async (importOriginal) => ({
  ...(await importOriginal<typeof GadgetApiModule>()),
  createGadgetFromTemplate: vi.fn(),
  getGadgetTemplate: vi.fn(),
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
  it("shows the template and makes the viewer's own gadget from it", async () => {
    vi.mocked(getGadgetTemplate).mockResolvedValue(SUMMARY);
    vi.mocked(createGadgetFromTemplate).mockResolvedValue(gadgetFixture({ id: "mine" }));
    renderWithGadgets(<GadgetTemplatePage />, {
      path: "/gadget/template/tpl-1",
      route: "/gadget/template/:templateId",
    });

    expect(await screen.findByRole("heading", { name: "Onboarding course" })).toBeInTheDocument();
    expect(screen.getByText("Template from alice@example.com")).toBeInTheDocument();
    expect(screen.getByText("lessons: 2 records")).toBeInTheDocument();
    expect(getGadgetTemplate).toHaveBeenCalledWith("tpl-1", expect.anything());
    fireEvent.click(screen.getByRole("button", { name: "Use this template" }));

    await waitFor(() => expect(createGadgetFromTemplate).toHaveBeenCalledWith("tpl-1"));
    await waitFor(() =>
      expect(screen.getByRole("status", { name: "location" })).toHaveTextContent("/gadget/mine"),
    );
  });

  it("says when the template can't be opened", async () => {
    vi.mocked(getGadgetTemplate).mockRejectedValue(new Error("Template not found"));
    renderWithGadgets(<GadgetTemplatePage />, {
      path: "/gadget/template/nope",
      route: "/gadget/template/:templateId",
    });

    expect(await screen.findByText(/Template not found/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Use this template" })).toBeNull();
  });
});
