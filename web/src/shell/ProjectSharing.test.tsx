import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { copyText } from "@/lib/clipboard";
import {
  getProject,
  listProjectIdentities,
  listProjectShares,
  revokeProjectShare,
  setProjectShareRole,
  shareProject,
  updateProjectConfig,
} from "@/lib/projectsApi";
import { ProjectReviewersSection, ProjectSharingSection } from "./ProjectSharing";

vi.mock("@/lib/projectsApi", () => ({
  getProject: vi.fn(),
  listProjectIdentities: vi.fn(),
  listProjectShares: vi.fn(),
  revokeProjectShare: vi.fn(),
  setProjectShareRole: vi.fn(),
  shareProject: vi.fn(),
  updateProjectConfig: vi.fn(),
}));
vi.mock("@/lib/clipboard", () => ({ copyText: vi.fn() }));

const projectUrl = `${window.location.origin}/projects/proj_1`;

function renderSection(otherProjectIds: string[] = []) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // The viewer's projects, as the sidebar has already loaded them.
  queryClient.setQueryData(
    ["projects"],
    ["proj_1", ...otherProjectIds].map((id) => ({ id, name: id })),
  );
  return render(
    <QueryClientProvider client={queryClient}>
      <ProjectSharingSection projectId="proj_1" />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.mocked(getProject).mockResolvedValue({
    id: "proj_1",
    name: "Demo board",
    owner_user_id: "owner@example.com",
  } as Awaited<ReturnType<typeof getProject>>);
  vi.mocked(listProjectShares).mockResolvedValue({
    owner_user_id: "owner@example.com",
    data: [],
  } as unknown as Awaited<ReturnType<typeof listProjectShares>>);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("ProjectSharingSection copy URL", () => {
  it("copies the absolute project URL and confirms", async () => {
    vi.mocked(copyText).mockResolvedValue();
    renderSection();

    fireEvent.click(await screen.findByTestId("project-share-copy-link"));

    expect(copyText).toHaveBeenCalledWith(projectUrl);
    expect(await screen.findByText("Copied")).toBeTruthy();
  });

  it("shows the URL to copy by hand when the clipboard is unavailable", async () => {
    vi.mocked(copyText).mockRejectedValue(new Error("Clipboard API not available"));
    vi.spyOn(console, "warn").mockImplementation(() => {});
    renderSection();

    fireEvent.click(await screen.findByTestId("project-share-copy-link"));

    expect(await screen.findByText(projectUrl)).toBeTruthy();
    expect(screen.getByText("Copy URL")).toBeTruthy();
  });
});

function sharedWith(viewerRole: "manager" | "member") {
  vi.mocked(getProject).mockResolvedValue({
    id: "proj_1",
    name: "Demo board",
    owner_user_id: "owner@example.com",
    shared: true,
  } as Awaited<ReturnType<typeof getProject>>);
  vi.mocked(listProjectShares).mockResolvedValue({
    owner_user_id: "owner@example.com",
    viewer_role: viewerRole,
    data: [
      { user_id: "boss@example.com", created_at: 1, role: "manager" },
      { user_id: "pat@example.com", created_at: 2, role: "member" },
    ],
  });
}

describe("ProjectSharingSection roles", () => {
  it("lets a Manager invite, remove and promote members but not demote or remove Managers", async () => {
    sharedWith("manager");
    vi.mocked(revokeProjectShare).mockResolvedValue();
    vi.mocked(setProjectShareRole).mockResolvedValue({
      user_id: "pat@example.com",
      created_at: 2,
      role: "manager",
    } as Awaited<ReturnType<typeof setProjectShareRole>>);
    renderSection();

    expect(await screen.findByTestId("project-share-input")).toBeTruthy();
    // The Manager row is a label; the member row has the role menu.
    const labels = (await screen.findAllByTestId("project-share-role-label")).map(
      (el) => el.textContent,
    );
    expect(labels).toEqual(["Manager"]);
    const picker = screen.getByRole("combobox", { name: "Role for pat@example.com" });
    picker.focus();
    fireEvent.keyDown(picker, { key: "Enter" });
    // The Manager is told the promotion is the owner's to undo.
    fireEvent.click(
      await screen.findByRole("option", { name: /^Manager.*only the owner can undo$/ }),
    );
    await waitFor(() =>
      expect(vi.mocked(setProjectShareRole)).toHaveBeenCalledWith(
        "proj_1",
        "pat@example.com",
        "manager",
      ),
    );
    const revokes = screen.getAllByTestId("project-share-revoke");
    expect(revokes).toHaveLength(1);
    fireEvent.click(revokes[0] as HTMLElement);
    await waitFor(() =>
      expect(vi.mocked(revokeProjectShare).mock.calls[0]?.[1]).toBe("pat@example.com"),
    );
  });

  it("shows a member the list read-only", async () => {
    sharedWith("member");
    renderSection();

    expect(await screen.findAllByTestId("project-share-role-label")).toHaveLength(2);
    expect(screen.queryByTestId("project-share-input")).toBeNull();
    expect(screen.queryByTestId("project-share-revoke")).toBeNull();
  });

  it("gives the owner a role picker per member", async () => {
    vi.mocked(listProjectShares).mockResolvedValue({
      owner_user_id: "owner@example.com",
      viewer_role: "owner",
      data: [{ user_id: "pat@example.com", created_at: 2, role: "manager" }],
    });
    renderSection();

    const picker = await screen.findByTestId("project-share-role");
    expect(picker.textContent).toContain("Manager");
    expect(screen.getByTestId("project-share-revoke")).toBeTruthy();
  });
});

describe("ProjectSharingSection suggestions", () => {
  function sharesById(lists: Record<string, Awaited<ReturnType<typeof listProjectShares>>>) {
    vi.mocked(listProjectShares).mockImplementation(async (projectId) => {
      const list = lists[projectId];
      if (!list) throw new Error("Not a member of this project");
      return list;
    });
  }

  it("suggests people from the viewer's other projects, leaving out who already has access", async () => {
    const user = userEvent.setup();
    sharesById({
      proj_1: {
        owner_user_id: "owner@example.com",
        viewer_role: "owner",
        data: [{ user_id: "pat@example.com", created_at: 1, role: "member" }],
      },
      proj_2: {
        owner_user_id: "dana.lee@example.com",
        data: [
          { user_id: "pat@example.com", created_at: 1 },
          { user_id: "daniel.kim@example.com", created_at: 2 },
        ],
      },
      proj_3: { owner_user_id: "owner@example.com", data: [] },
    });
    vi.mocked(shareProject).mockResolvedValue({} as Awaited<ReturnType<typeof shareProject>>);
    // The viewer can't read proj_4's members; it just adds nobody.
    renderSection(["proj_2", "proj_3", "proj_4"]);

    const field = await screen.findByRole("combobox", { name: "User to share with" });
    // Other projects are read only once the viewer starts adding someone.
    expect(vi.mocked(listProjectShares).mock.calls.map(([id]) => id)).toEqual(["proj_1"]);
    await user.type(field, "Dan");

    const options = await screen.findAllByRole("option");
    expect(options.map((option) => option.textContent)).toEqual([
      "Dana Leedana.lee@example.com",
      "Daniel Kimdaniel.kim@example.com",
    ]);
    await user.clear(field);
    await user.type(field, "pat");
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());

    await user.clear(field);
    await user.type(field, "kim");
    await user.click(await screen.findByRole("option", { name: /Daniel Kim/ }));
    expect(field).toHaveValue("daniel.kim@example.com");
    await user.click(screen.getByTestId("project-share-add"));
    await waitFor(() =>
      expect(vi.mocked(shareProject).mock.calls[0]?.slice(0, 2)).toEqual([
        "proj_1",
        "daniel.kim@example.com",
      ]),
    );
  });

  it("picks a suggestion with the keyboard instead of sharing what was typed", async () => {
    const user = userEvent.setup();
    sharesById({
      proj_1: { owner_user_id: "owner@example.com", viewer_role: "owner", data: [] },
      proj_2: {
        owner_user_id: "dana.lee@example.com",
        data: [{ user_id: "daniel.kim@example.com", created_at: 2 }],
      },
    });
    renderSection(["proj_2"]);

    const field = await screen.findByRole("combobox", { name: "User to share with" });
    await user.type(field, "dan");
    expect(await screen.findAllByRole("option")).toHaveLength(2);
    await user.keyboard("{ArrowDown}{ArrowDown}{Enter}");

    expect(field).toHaveValue("daniel.kim@example.com");
    expect(shareProject).not.toHaveBeenCalled();
  });

  it("still shares with an ID nobody suggested", async () => {
    const user = userEvent.setup();
    vi.mocked(shareProject).mockResolvedValue({} as Awaited<ReturnType<typeof shareProject>>);
    renderSection();

    await user.type(
      await screen.findByRole("combobox", { name: "User to share with" }),
      "new.person@example.com{Enter}",
    );
    expect(screen.queryByRole("listbox")).toBeNull();
    await waitFor(() =>
      expect(vi.mocked(shareProject).mock.calls[0]?.slice(0, 2)).toEqual([
        "proj_1",
        "new.person@example.com",
      ]),
    );
  });
});

describe("ProjectReviewersSection", () => {
  const reviewer = "a".repeat(32);
  const managed = "b".repeat(32);

  function withPersonas(config: Record<string, unknown>, shared = false) {
    vi.mocked(getProject).mockResolvedValue({
      id: "proj_1",
      name: "Demo board",
      owner_user_id: "owner@example.com",
      shared,
      config: { product_approvers: ["pat@example.com"], ...config },
    } as Awaited<ReturnType<typeof getProject>>);
    vi.mocked(listProjectIdentities).mockResolvedValue([
      { id: "orchestrator", name: "Lead", builtin: true },
      { id: reviewer, name: "Reviewer", builtin: false },
      { id: managed, name: "Managed Reviewer", builtin: false },
    ] as Awaited<ReturnType<typeof listProjectIdentities>>);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <ProjectReviewersSection projectId="proj_1" />
      </QueryClientProvider>,
    );
  }

  it("starts from the Reviewer and adds a second persona, keeping other settings", async () => {
    const user = userEvent.setup();
    vi.mocked(updateProjectConfig).mockResolvedValue(
      {} as Awaited<ReturnType<typeof updateProjectConfig>>,
    );
    withPersonas({});

    await waitFor(() =>
      expect(screen.getByTestId("reviewer-list").textContent).toBe("Reviewer (default)"),
    );
    expect(screen.getByTestId("reviewers-hint").textContent).toContain(
      "only those listed can approve",
    );
    await user.click(await screen.findByRole("combobox", { name: "Persona to add as a reviewer" }));
    expect(screen.queryByRole("option", { name: "Lead" })).toBeNull();
    await user.click(screen.getByRole("option", { name: "Managed Reviewer" }));
    await user.click(screen.getByTestId("reviewer-add"));

    await waitFor(() =>
      expect(updateProjectConfig).toHaveBeenCalledWith("proj_1", {
        product_approvers: ["pat@example.com"],
        reviewer_identities: [reviewer, managed],
      }),
    );
  });

  it("reads one stored ID as a list and removes back to the default", async () => {
    vi.mocked(updateProjectConfig).mockResolvedValue(
      {} as Awaited<ReturnType<typeof updateProjectConfig>>,
    );
    withPersonas({ reviewer_identities: managed });

    expect(await screen.findByText("Managed Reviewer")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Remove Managed Reviewer as a reviewer" }));
    await waitFor(() =>
      expect(updateProjectConfig).toHaveBeenCalledWith("proj_1", {
        product_approvers: ["pat@example.com"],
      }),
    );
  });

  it("shows a member the reviewers read-only", async () => {
    withPersonas({ reviewer_identities: [reviewer, managed] }, true);

    expect(await screen.findByText("Managed Reviewer")).toBeTruthy();
    expect(screen.queryByRole("combobox", { name: "Persona to add as a reviewer" })).toBeNull();
    expect(screen.queryByRole("button", { name: /as a reviewer/ })).toBeNull();
  });
});
