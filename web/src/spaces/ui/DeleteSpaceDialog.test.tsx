import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { DeleteSpaceDialog } from "./DeleteSpaceDialog";
import { SPACES_INFO, renderWithSpaces } from "./testUtils";

const SPACE = { id: "board", name: "Launch board" };

describe("Delete space dialog", () => {
  it("promises undo only to the space's owner, where the server can restore it", () => {
    renderWithSpaces(<DeleteSpaceDialog space={SPACE} undoable onClose={() => undefined} />, {
      info: SPACES_INFO,
    });
    expect(screen.getByRole("dialog", { name: "Delete space?" })).toHaveTextContent(
      "You can undo this from the notice that follows.",
    );
  });

  it("says a manager who isn't the owner can't undo the delete", () => {
    renderWithSpaces(<DeleteSpaceDialog space={SPACE} onClose={() => undefined} />, {
      info: SPACES_INFO,
    });
    const dialog = screen.getByRole("dialog", { name: "Delete space?" });
    expect(dialog).toHaveTextContent("This can’t be undone.");
    expect(dialog).not.toHaveTextContent("You can undo this");
  });

  it("says it can't be undone where the server cannot restore a space", () => {
    renderWithSpaces(<DeleteSpaceDialog space={SPACE} undoable onClose={() => undefined} />, {
      info: { ...SPACES_INFO, space_restore: false },
    });
    expect(screen.getByRole("dialog", { name: "Delete space?" })).toHaveTextContent(
      "This can’t be undone.",
    );
  });
});
