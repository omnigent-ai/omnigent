import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createSpaceFromTemplate, listSpaceTemplateShares } from "@/spaces/api/spaceApi";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";
import { SharedSpaceTemplates } from "./SharedSpaceTemplates";
import { SPACES_INFO, spaceFixture, renderWithSpaces } from "./testUtils";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  createSpaceFromTemplate: vi.fn(),
  listSpaceTemplateShares: vi.fn(),
}));

afterEach(() => vi.clearAllMocks());

const COURSE = { id: "course", name: "Onboarding course", owner_email: "alice@example.com" };

describe("templates shared with the viewer", () => {
  it("makes the viewer's own space from one", async () => {
    vi.mocked(listSpaceTemplateShares).mockResolvedValue([COURSE]);
    const made = spaceFixture({ id: "mine", name: "Onboarding course" });
    vi.mocked(createSpaceFromTemplate).mockResolvedValue(made);
    const onCreated = vi.fn();
    renderWithSpaces(<SharedSpaceTemplates onCreated={onCreated} />);

    expect(await screen.findByText("From alice@example.com")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Onboarding course" }));

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(made));
    expect(createSpaceFromTemplate).toHaveBeenCalledWith("course");
  });

  it("lists the viewer's own templates above the ones shared with them", async () => {
    vi.mocked(listSpaceTemplateShares).mockResolvedValue([
      { id: "shared", name: "Shared course", owner_email: "alice@example.com", shared_via: "user" },
      { id: "mine", name: "My course", owner_email: "bob@example.com", shared_via: "owner" },
    ]);
    renderWithSpaces(<SharedSpaceTemplates onCreated={vi.fn()} />);

    const own = await screen.findByRole("region", { name: "Your templates" });
    const shared = screen.getByRole("region", { name: "Shared with you" });
    expect(own).toHaveTextContent("My course");
    expect(own).not.toHaveTextContent("Shared course");
    expect(shared).toHaveTextContent("Shared course");
    expect(shared).not.toHaveTextContent("My course");
    // Your templates comes first in the page.
    expect(own.compareDocumentPosition(shared) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("lists the viewer's own templates on a single-user server", async () => {
    vi.mocked(listSpaceTemplateShares).mockResolvedValue([
      { id: "mine", name: "My course", owner_email: "bob@example.com", shared_via: "owner" },
    ]);
    renderWithSpaces(<SharedSpaceTemplates onCreated={vi.fn()} />, {
      info: { ...SPACES_INFO, single_user: true },
    });

    expect(await screen.findByRole("region", { name: "Your templates" })).toHaveTextContent(
      "My course",
    );
  });

  it("shows only Your templates when nothing else is shared with the viewer", async () => {
    vi.mocked(listSpaceTemplateShares).mockResolvedValue([
      { id: "mine", name: "My course", owner_email: "bob@example.com", shared_via: "owner" },
    ]);
    renderWithSpaces(<SharedSpaceTemplates onCreated={vi.fn()} />);

    expect(await screen.findByRole("region", { name: "Your templates" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Shared with you" })).toBeNull();
  });

  it("lists templates from an older server, which doesn't say how they are shared, as shared", async () => {
    vi.mocked(listSpaceTemplateShares).mockResolvedValue([COURSE]);
    renderWithSpaces(<SharedSpaceTemplates onCreated={vi.fn()} />);

    const shared = await screen.findByRole("region", { name: "Shared with you" });
    expect(shared).toHaveTextContent("Onboarding course");
    expect(screen.queryByRole("region", { name: "Your templates" })).toBeNull();
  });

  it("shows the failure with a way to try again", async () => {
    vi.mocked(listSpaceTemplateShares).mockResolvedValue([COURSE]);
    vi.mocked(createSpaceFromTemplate).mockRejectedValue(new Error("Template unpublished."));
    renderWithSpaces(<SharedSpaceTemplates onCreated={vi.fn()} />);

    fireEvent.click(await screen.findByRole("button", { name: "Onboarding course" }));
    expect(await screen.findByText(/Template unpublished/)).toBeInTheDocument();
  });

  it("says when the templates couldn't be loaded, and loads them on retry", async () => {
    vi.mocked(listSpaceTemplateShares)
      .mockRejectedValueOnce(new Error("Server unavailable."))
      .mockResolvedValueOnce([COURSE]);
    renderWithSpaces(<SharedSpaceTemplates onCreated={vi.fn()} />);

    expect(await screen.findByText(/Server unavailable/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /try again|retry/i }));
    expect(await screen.findByRole("button", { name: "Onboarding course" })).toBeInTheDocument();
  });

  it("is shown through a deployment's own access rules, with no grants kept here", async () => {
    vi.mocked(listSpaceTemplateShares).mockResolvedValue([COURSE]);
    renderWithSpaces(<SharedSpaceTemplates onCreated={vi.fn()} />, {
      info: { ...SPACES_INFO, space_sharing: false, space_template_links: true },
    });
    expect(await screen.findByRole("button", { name: "Onboarding course" })).toBeInTheDocument();
  });

  it("keeps the owner's own templates with space sharing off", async () => {
    vi.mocked(listSpaceTemplateShares).mockResolvedValue([
      { id: "mine", name: "My course", owner_email: "bob@example.com", shared_via: "owner" },
    ]);
    renderWithSpaces(<SharedSpaceTemplates onCreated={vi.fn()} />, {
      info: { ...SPACES_INFO, space_sharing: false, space_template_links: false },
    });
    expect(await screen.findByRole("region", { name: "Your templates" })).toHaveTextContent(
      "My course",
    );
  });

  it("isn't shown where the server lists no templates, or nothing is shared", async () => {
    vi.mocked(listSpaceTemplateShares).mockResolvedValue([COURSE]);
    for (const info of [
      { ...SPACES_INFO, space_templates: false },
      { ...SPACES_INFO, space_templates: undefined },
    ]) {
      const { unmount } = renderWithSpaces(<SharedSpaceTemplates onCreated={vi.fn()} />, {
        info,
      });
      expect(screen.queryByText("Shared with you")).toBeNull();
      unmount();
    }
    expect(listSpaceTemplateShares).not.toHaveBeenCalled();

    vi.mocked(listSpaceTemplateShares).mockResolvedValue([]);
    renderWithSpaces(<SharedSpaceTemplates onCreated={vi.fn()} />);
    await waitFor(() => expect(listSpaceTemplateShares).toHaveBeenCalled());
    expect(screen.queryByText("Shared with you")).toBeNull();
  });
});
