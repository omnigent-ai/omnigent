import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createSpaceFromTemplate, getSpaceTemplate } from "@/spaces/api/spaceApi";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";
import { SpaceFrame } from "@/spaces/host/SpaceFrame";
import { SpaceTemplatePage } from "./SpaceTemplatePage";
import { SPACES_INFO, spaceFixture, renderWithSpaces } from "./testUtils";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  createSpaceFromTemplate: vi.fn(),
  getSpaceTemplate: vi.fn(),
}));

vi.mock("@/spaces/host/SpaceFrame", () => ({ SpaceFrame: vi.fn(() => null) }));

afterEach(() => vi.clearAllMocks());

const SAMPLE_DATA_INFO = { ...SPACES_INFO, space_template_sample_data: true };

const SUMMARY = {
  id: "tpl-1",
  name: "Onboarding course",
  owner_email: "alice@example.com",
  capabilities: ["data.read"],
  collections: ["lessons"],
  default_records: { lessons: 2 },
  guide: null,
  html: "<p>Lessons</p>",
  sdk_version: 1,
  collection_defaults: { lessons: [{ id: "lesson-1", value: { title: "Sample lesson" } }] },
};

describe("a template's link", () => {
  it("makes the viewer's own space from it with its name and sample data, and starts its session", async () => {
    vi.mocked(getSpaceTemplate).mockResolvedValue(SUMMARY);
    vi.mocked(createSpaceFromTemplate).mockResolvedValue(spaceFixture({ id: "mine" }));
    renderWithSpaces(<SpaceTemplatePage />, {
      info: SAMPLE_DATA_INFO,
      path: "/space/template/tpl-1",
      route: "/space/template/:templateId",
    });

    expect(await screen.findByRole("heading", { name: "Onboarding course" })).toBeInTheDocument();
    expect(document.title).toBe("Onboarding course · Spaces");
    expect(screen.getByText("Template from alice@example.com")).toBeInTheDocument();
    expect(screen.getByText("lessons: 2 records")).toBeInTheDocument();
    expect(getSpaceTemplate).toHaveBeenCalledWith("tpl-1", expect.anything());
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveValue("Onboarding course");
    expect(screen.getByRole("checkbox", { name: "Start with sample data" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Start the space’s session now" })).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Use this template" }));

    await waitFor(() =>
      expect(createSpaceFromTemplate).toHaveBeenCalledWith("tpl-1", {
        name: "Onboarding course",
        sampleData: true,
      }),
    );
    // The session is started: New session opens with the space beside it.
    await waitFor(() =>
      expect(screen.getByRole("status", { name: "location" })).toHaveTextContent(
        /space_start=mine/,
      ),
    );
  });

  it("sends the name the viewer typed, and lists the space without a session when that is unchecked", async () => {
    vi.mocked(getSpaceTemplate).mockResolvedValue(SUMMARY);
    vi.mocked(createSpaceFromTemplate).mockResolvedValue(spaceFixture({ id: "mine" }));
    renderWithSpaces(<SpaceTemplatePage />, {
      info: SAMPLE_DATA_INFO,
      path: "/space/template/tpl-1",
      route: "/space/template/:templateId",
    });

    const name = await screen.findByRole("textbox", { name: "Name" });
    fireEvent.change(name, { target: { value: "  My course  " } });
    fireEvent.click(screen.getByRole("checkbox", { name: "Start the space’s session now" }));
    fireEvent.click(screen.getByRole("button", { name: "Use this template" }));

    await waitFor(() =>
      expect(createSpaceFromTemplate).toHaveBeenCalledWith("tpl-1", {
        name: "My course",
        sampleData: true,
      }),
    );
    await waitFor(() =>
      expect(screen.getByRole("status", { name: "location" })).toHaveTextContent(/^\/space$/),
    );
  });

  it("makes the space without sample data when that is unchecked", async () => {
    vi.mocked(getSpaceTemplate).mockResolvedValue(SUMMARY);
    vi.mocked(createSpaceFromTemplate).mockResolvedValue(spaceFixture({ id: "mine" }));
    renderWithSpaces(<SpaceTemplatePage />, {
      info: SAMPLE_DATA_INFO,
      path: "/space/template/tpl-1",
      route: "/space/template/:templateId",
    });

    fireEvent.click(await screen.findByRole("checkbox", { name: "Start with sample data" }));
    expect(screen.getByRole("checkbox", { name: "Start with sample data" })).not.toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Use this template" }));

    await waitFor(() =>
      expect(createSpaceFromTemplate).toHaveBeenCalledWith("tpl-1", {
        name: "Onboarding course",
        sampleData: false,
      }),
    );
  });

  it("hides the sample data choice for a template with no records, and sends none", async () => {
    vi.mocked(getSpaceTemplate).mockResolvedValue({ ...SUMMARY, default_records: {} });
    vi.mocked(createSpaceFromTemplate).mockResolvedValue(spaceFixture({ id: "mine" }));
    renderWithSpaces(<SpaceTemplatePage />, {
      info: SAMPLE_DATA_INFO,
      path: "/space/template/tpl-1",
      route: "/space/template/:templateId",
    });

    await screen.findByRole("heading", { name: "Onboarding course" });
    expect(screen.queryByRole("checkbox", { name: "Start with sample data" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Use this template" }));

    await waitFor(() =>
      expect(createSpaceFromTemplate).toHaveBeenCalledWith("tpl-1", {
        name: "Onboarding course",
        sampleData: undefined,
      }),
    );
  });

  it("keeps the name and choices the viewer made when a try fails, and retries with them", async () => {
    vi.mocked(getSpaceTemplate).mockResolvedValue(SUMMARY);
    vi.mocked(createSpaceFromTemplate)
      .mockRejectedValueOnce(new Error("The server is unavailable."))
      .mockResolvedValueOnce(spaceFixture({ id: "mine" }));
    renderWithSpaces(<SpaceTemplatePage />, {
      info: SAMPLE_DATA_INFO,
      path: "/space/template/tpl-1",
      route: "/space/template/:templateId",
    });

    fireEvent.change(await screen.findByRole("textbox", { name: "Name" }), {
      target: { value: "My course" },
    });
    fireEvent.click(screen.getByRole("checkbox", { name: "Start with sample data" }));
    fireEvent.click(screen.getByRole("button", { name: "Use this template" }));
    expect(await screen.findByText(/The server is unavailable/)).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveValue("My course");
    expect(screen.getByRole("checkbox", { name: "Start with sample data" })).not.toBeChecked();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(createSpaceFromTemplate).toHaveBeenLastCalledWith("tpl-1", {
        name: "My course",
        sampleData: false,
      }),
    );
  });

  it("doesn't make a space with a blank name", async () => {
    vi.mocked(getSpaceTemplate).mockResolvedValue(SUMMARY);
    renderWithSpaces(<SpaceTemplatePage />, {
      info: SAMPLE_DATA_INFO,
      path: "/space/template/tpl-1",
      route: "/space/template/:templateId",
    });

    fireEvent.change(await screen.findByRole("textbox", { name: "Name" }), {
      target: { value: "   " },
    });
    expect(screen.getByRole("button", { name: "Use this template" })).toBeDisabled();
    expect(createSpaceFromTemplate).not.toHaveBeenCalled();
  });

  it("says when the template can't be opened", async () => {
    vi.mocked(getSpaceTemplate).mockRejectedValue(new Error("Template not found"));
    renderWithSpaces(<SpaceTemplatePage />, {
      info: SAMPLE_DATA_INFO,
      path: "/space/template/nope",
      route: "/space/template/:templateId",
    });

    expect(await screen.findByText(/Template not found/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Use this template" })).toBeNull();
  });
  it("hides the sample-data choice where the server does not say it honors it", async () => {
    vi.mocked(getSpaceTemplate).mockResolvedValue(SUMMARY);
    renderWithSpaces(<SpaceTemplatePage />, {
      info: SPACES_INFO,
      path: "/space/template/tpl-1",
      route: "/space/template/:templateId",
    });

    await screen.findByRole("heading", { name: "Onboarding course" });
    expect(screen.queryByRole("checkbox", { name: "Start with sample data" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Use this template" }));

    await waitFor(() =>
      expect(createSpaceFromTemplate).toHaveBeenCalledWith("tpl-1", {
        name: "Onboarding course",
        sampleData: undefined,
      }),
    );
  });

  it("previews the template's page with its sample records", async () => {
    vi.mocked(getSpaceTemplate).mockResolvedValue(SUMMARY);
    renderWithSpaces(<SpaceTemplatePage />, {
      info: SAMPLE_DATA_INFO,
      path: "/space/template/tpl-1",
      route: "/space/template/:templateId",
    });

    fireEvent.click(await screen.findByRole("button", { name: "Preview" }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(vi.mocked(SpaceFrame).mock.lastCall?.[0]).toMatchObject({
      content: expect.objectContaining({ html: "<p>Lessons</p>" }),
      previewRecords: SUMMARY.collection_defaults,
    });
    expect(
      screen.getByText("This preview runs with sample data. Nothing you change here is saved."),
    ).toBeInTheDocument();
    expect(createSpaceFromTemplate).not.toHaveBeenCalled();
  });

  it("offers no preview from a server that doesn't send the template's page", async () => {
    vi.mocked(getSpaceTemplate).mockResolvedValue({ ...SUMMARY, html: null });
    renderWithSpaces(<SpaceTemplatePage />, {
      info: SAMPLE_DATA_INFO,
      path: "/space/template/tpl-1",
      route: "/space/template/:templateId",
    });

    await screen.findByRole("heading", { name: "Onboarding course" });
    expect(screen.queryByRole("button", { name: "Preview" })).toBeNull();
  });
});
