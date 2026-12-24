import { fireEvent, render, screen } from "@testing-library/react";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { DrawioPreview } from "./DrawioPreview";

const page = (name: string, label: string) =>
  `<diagram name="${name}"><mxGraphModel><root><mxCell id="0"/><mxCell id="1" parent="0"/><mxCell id="a" value="${label}" style="rounded=1;" vertex="1" parent="1"><mxGeometry width="120" height="60" as="geometry"/></mxCell></root></mxGraphModel></diagram>`;

beforeAll(() => {
  // jsdom has no object URLs; name each after its blob so a test can tell pages apart.
  let made = 0;
  URL.createObjectURL = vi.fn(() => `blob:drawing-${++made}`);
  URL.revokeObjectURL = vi.fn();
});

describe("DrawioPreview", () => {
  it("draws the file as a zoomable image, one page per tab", async () => {
    render(
      <DrawioPreview
        content={`<mxfile>${page("Flow", "Start")}${page("Legend", "Key")}</mxfile>`}
        path="docs/flow.drawio"
      />,
    );

    const first = await screen.findByRole("img", { name: "flow.drawio: Flow" });
    expect(screen.getByRole("tab", { name: "Flow" })).toHaveAttribute("aria-selected", "true");
    // The pan/zoom controls come with the image.
    expect(screen.getByRole("button", { name: "Zoom in" })).toBeEnabled();

    fireEvent.click(screen.getByRole("tab", { name: "Legend" }));

    const second = await screen.findByRole("img", { name: "flow.drawio: Legend" });
    expect(second.getAttribute("src")).not.toBe(first.getAttribute("src"));
    expect(URL.revokeObjectURL).toHaveBeenCalledWith(first.getAttribute("src"));
  });

  it("moves between page tabs with the arrow keys and survives a save that drops pages", async () => {
    const file = (...names: string[]) =>
      `<mxfile>${names.map((name) => page(name, name)).join("")}</mxfile>`;
    const view = render(<DrawioPreview content={file("One", "Two", "Three")} path="flow.drawio" />);
    await screen.findByRole("img", { name: "flow.drawio: One" });

    fireEvent.keyDown(screen.getByRole("tab", { name: "One" }), { key: "ArrowLeft" });
    await screen.findByRole("img", { name: "flow.drawio: Three" });
    expect(screen.getByRole("tab", { name: "Three" })).toHaveFocus();

    // The third page is gone: the last page left is shown, and stays chosen when pages return.
    view.rerender(<DrawioPreview content={file("One", "Two")} path="flow.drawio" />);
    await screen.findByRole("img", { name: "flow.drawio: Two" });
    view.rerender(<DrawioPreview content={file("One", "Two", "Three")} path="flow.drawio" />);
    await screen.findByRole("tab", { name: "Three" });
    expect(screen.getByRole("tab", { name: "Two" })).toHaveAttribute("aria-selected", "true");
  });

  it("says why a file that isn't a diagram can't be drawn", async () => {
    render(<DrawioPreview content="<svg/>" path="broken.drawio" />);

    expect(await screen.findByText(/This is not a draw\.io diagram/)).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });
});
