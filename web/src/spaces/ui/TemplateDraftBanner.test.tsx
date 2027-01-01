import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { getSpaceRevision, publishSpaceRevision } from "@/spaces/api/spaceApi";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";
import { SpaceFrame } from "@/spaces/host/SpaceFrame";
import { TemplateDraftBanner } from "./TemplateDraftBanner";
import { renderWithSpaces, spaceFixture } from "./testUtils";

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  getSpaceRevision: vi.fn(),
  publishSpaceRevision: vi.fn(),
}));

vi.mock("@/spaces/host/SpaceFrame", () => ({ SpaceFrame: vi.fn(() => null) }));

afterEach(() => vi.clearAllMocks());

const DRAFT = spaceFixture({
  id: "course",
  name: "Onboarding course",
  share_mode: "template",
  version: "3",
  published_revision: "rev-1",
  pending_revision_id: "rev-2",
});

const DRAFT_REVISION = {
  revision_id: "rev-2",
  html: "<p>Lessons</p>",
  sdk_version: 1,
  capabilities: ["data.read"],
  collection_defaults: { lessons: [{ id: "lesson-1", value: { title: "Made up" } }] },
};

describe("a template draft", () => {
  it("says the draft is not published, with Preview and Publish template", () => {
    renderWithSpaces(<TemplateDraftBanner space={DRAFT} onPublished={vi.fn()} />);

    const banner = screen.getByRole("region", { name: "Template draft" });
    expect(banner).toHaveTextContent(
      "Template draft. People you share it with get this page and its sample data, not this space's records.",
    );
    expect(within(banner).getByRole("button", { name: "Preview" })).toBeInTheDocument();
    expect(within(banner).getByRole("button", { name: "Publish template" })).toBeInTheDocument();
  });

  it("previews the pending revision, with its sample records", async () => {
    vi.mocked(getSpaceRevision).mockResolvedValue(DRAFT_REVISION);
    renderWithSpaces(<TemplateDraftBanner space={DRAFT} onPublished={vi.fn()} />);

    fireEvent.click(screen.getByRole("button", { name: "Preview" }));

    expect(
      await screen.findByRole("dialog", { name: "Preview of the template" }),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(getSpaceRevision).toHaveBeenCalledWith("course", "rev-2", expect.anything()),
    );
    expect(
      screen.getByText("This preview runs with sample data. Nothing you change here is saved."),
    ).toBeInTheDocument();
    // The frame gets the pending page and its sample records, not the published space's.
    await waitFor(() =>
      expect(vi.mocked(SpaceFrame).mock.lastCall?.[0]).toMatchObject({
        content: expect.objectContaining({ html: "<p>Lessons</p>" }),
        previewRecords: DRAFT_REVISION.collection_defaults,
      }),
    );
    expect(publishSpaceRevision).not.toHaveBeenCalled();
  });

  it("publishes the pending revision only after the sample data is confirmed as made up", async () => {
    vi.mocked(publishSpaceRevision).mockResolvedValue(DRAFT);
    const onPublished = vi.fn();
    renderWithSpaces(<TemplateDraftBanner space={DRAFT} onPublished={onPublished} />);

    fireEvent.click(screen.getByRole("button", { name: "Publish template" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish this template?" });
    const confirm = within(dialog).getByRole("button", { name: "Publish template" });
    expect(confirm).toBeDisabled();

    fireEvent.click(within(dialog).getByRole("checkbox", { name: /sample data is made up/ }));
    expect(confirm).toBeEnabled();
    fireEvent.click(confirm);

    await waitFor(() => expect(publishSpaceRevision).toHaveBeenCalledWith("course", "rev-2", "3"));
    await waitFor(() => expect(onPublished).toHaveBeenCalledTimes(1));
  });

  it("publishes the revision it was confirmed for, even after a newer draft arrives", async () => {
    vi.mocked(publishSpaceRevision).mockResolvedValue(DRAFT);
    const { rerender } = renderWithSpaces(
      <TemplateDraftBanner space={DRAFT} onPublished={vi.fn()} />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Publish template" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish this template?" });
    fireEvent.click(within(dialog).getByRole("checkbox", { name: /sample data is made up/ }));

    // The space refreshes with a newer draft while the dialog is open.
    rerender(
      <TemplateDraftBanner
        space={{ ...DRAFT, pending_revision_id: "rev-3", version: "4" }}
        onPublished={vi.fn()}
      />,
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Publish template" }));

    await waitFor(() => expect(publishSpaceRevision).toHaveBeenCalledWith("course", "rev-2", "3"));
    expect(publishSpaceRevision).not.toHaveBeenCalledWith("course", "rev-3", expect.anything());
  });

  it("keeps the dialog open and says so when publishing fails", async () => {
    vi.mocked(publishSpaceRevision).mockRejectedValue(new Error("The version changed."));
    const onPublished = vi.fn();
    renderWithSpaces(<TemplateDraftBanner space={DRAFT} onPublished={onPublished} />);

    fireEvent.click(screen.getByRole("button", { name: "Publish template" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish this template?" });
    fireEvent.click(within(dialog).getByRole("checkbox", { name: /sample data is made up/ }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Publish template" }));

    expect(await within(dialog).findByText(/The version changed/)).toBeInTheDocument();
    expect(onPublished).not.toHaveBeenCalled();
  });

  it("isn't shown where no revision is pending", () => {
    renderWithSpaces(
      <TemplateDraftBanner space={{ ...DRAFT, pending_revision_id: null }} onPublished={vi.fn()} />,
    );

    expect(screen.queryByRole("region", { name: "Template draft" })).toBeNull();
  });
});
