import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { DeleteSpaceDialog } from "./DeleteSpaceDialog";
import { renderWithSpaces } from "./testUtils";

const SPACE = { id: "board", name: "Launch board" };

describe("Delete space dialog", () => {
  it("says a delete can't be undone", () => {
    renderWithSpaces(<DeleteSpaceDialog space={SPACE} onClose={() => undefined} />);
    const dialog = screen.getByRole("dialog", { name: "Delete space?" });
    expect(dialog).toHaveTextContent("This can’t be undone.");
  });

  it("says discarding a draft can't be undone either", () => {
    renderWithSpaces(<DeleteSpaceDialog space={SPACE} draft onClose={() => undefined} />);
    const dialog = screen.getByRole("dialog", { name: "Discard draft?" });
    expect(dialog).toHaveTextContent("This can’t be undone.");
  });
});
