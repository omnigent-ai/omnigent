import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";

import { COPY_BRANCH_NAME_LABEL, PullRequestBranchRow } from "./PullRequestBranchRow";

const copyTextMock = vi.hoisted(() => vi.fn(async (_text: string) => {}));
vi.mock("@/lib/clipboard", () => ({ copyText: copyTextMock }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

afterEach(() => vi.clearAllMocks());

function renderRow(props: Partial<Parameters<typeof PullRequestBranchRow>[0]> = {}) {
  return render(
    <TooltipProvider>
      <PullRequestBranchRow
        repository="acme/app"
        headRef="feature/login"
        baseRef="main"
        lineTotals={{ added: 8209, removed: 43 }}
        {...props}
      />
    </TooltipProvider>,
  );
}

describe("PullRequestBranchRow", () => {
  it("reads base ← head, then the change's size, with no file count", () => {
    renderRow();
    const branches = screen.getByRole("group", { name: "Merges feature/login into main" });
    expect(branches).toHaveTextContent(/^main.*feature\/login$/);
    expect(branches.closest("p")).toHaveTextContent(/^mainfeature\/login\+8209−43$/);
    expect(screen.queryByText(/files?$/)).toBeNull();
  });

  it("copies the head branch's name, without a fork's owner", async () => {
    renderRow({ headRef: "fix-login", headRepositoryUrl: "https://github.com/alice/app" });
    expect(screen.getByText("alice:fix-login")).toHaveAttribute("title", "alice:fix-login");
    await userEvent.click(screen.getByRole("button", { name: COPY_BRANCH_NAME_LABEL }));
    expect(copyTextMock).toHaveBeenCalledWith("fix-login");
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith("Copied the branch name"));
  });

  it("says when the branch name couldn't be copied", async () => {
    copyTextMock.mockRejectedValueOnce(new Error("denied"));
    renderRow();
    await userEvent.click(screen.getByRole("button", { name: COPY_BRANCH_NAME_LABEL }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Couldn’t copy the branch name"));
  });

  it("keeps a long branch name whole in its tooltip", () => {
    const long = `olaf/${"really-long-branch-name-".repeat(6)}end`;
    renderRow({ headRef: long });
    expect(screen.getByText(long)).toHaveAttribute("title", long);
    expect(screen.getByText(long)).toHaveClass("truncate");
  });

  it("shows only the size while the branches are unknown, and nothing with neither", () => {
    const { container, rerender } = renderRow({ headRef: null });
    expect(screen.queryByRole("group")).toBeNull();
    expect(container).toHaveTextContent("+8209−43");
    rerender(
      <TooltipProvider>
        <PullRequestBranchRow repository="acme/app" headRef={null} />
      </TooltipProvider>,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
