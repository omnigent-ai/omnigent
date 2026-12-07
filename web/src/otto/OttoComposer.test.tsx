import { useState } from "react";
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ensureConversationStreamed } from "@/store/chatStore";
import type * as ChatStoreModule from "@/store/chatStore";
import { OTTO_IMAGES_ONLY_MESSAGE, OttoComposer } from "./OttoComposer";
import { renderWithOtto } from "./testUtils";

vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));
vi.mock("@/store/chatStore", async (importOriginal) => ({
  ...(await importOriginal<typeof ChatStoreModule>()),
  ensureConversationStreamed: vi.fn(),
}));
vi.mock("@/hooks/useSession", () => ({
  useSession: (id: string | null) => ({
    session: id ? { id, hostId: "host-1", contextWindow: 200_000, lastTotalTokens: 50_000 } : null,
    isLoading: false,
    error: null,
  }),
}));
// The shared host and model controls have their own tests; these stand-ins show which
// session they were given.
vi.mock("@/components/HostBadge", () => ({
  HostBadge: ({ sessionId, readOnly }: { sessionId: string; readOnly?: boolean }) => (
    <span data-testid="host-badge" data-read-only={String(readOnly === true)}>
      {sessionId}
    </span>
  ),
}));
vi.mock("@/components/composer/ScopedSessionComposerControls", () => ({
  ScopedSessionHarnessPicker: ({ sessionId }: { sessionId: string }) => (
    <span data-testid="model-picker">{sessionId}</span>
  ),
}));

const png = () => new File(["png"], "board.png", { type: "image/png" });

function Harness({
  sessionId = "otto-1",
  onSend = vi.fn(),
}: {
  sessionId?: string | null;
  onSend?: (text: string, images: File[]) => void;
}) {
  const [value, setValue] = useState("");
  const [images, setImages] = useState<File[]>([]);
  return (
    <OttoComposer
      sessionId={sessionId}
      value={value}
      onChange={setValue}
      images={images}
      onImagesChange={setImages}
      onSend={onSend}
      sending={false}
    />
  );
}

function chooseFiles(files: File[]) {
  const input = screen.getByTestId("otto-image-input");
  Object.defineProperty(input, "files", { value: files, configurable: true });
  fireEvent.change(input);
}

describe("Otto's composer", () => {
  beforeEach(() => vi.mocked(toast.error).mockClear());
  afterEach(cleanup);

  it("shows the session controls Otto uses and none a coding session adds", async () => {
    renderWithOtto(<Harness />);

    expect(screen.getByTestId("host-badge")).toHaveTextContent("otto-1");
    expect(screen.getByTestId("host-badge")).toHaveAttribute("data-read-only", "true");
    expect(screen.getByTestId("model-picker")).toHaveTextContent("otto-1");
    expect(screen.getByLabelText("25% of context used")).toBeInTheDocument();
    expect(ensureConversationStreamed).toHaveBeenCalledWith("otto-1");
    // No working directory, branch, permission mode or mentions.
    expect(screen.queryByTestId("composer-workspace-status")).toBeNull();
    expect(screen.queryByLabelText("Permission mode")).toBeNull();

    fireEvent.pointerDown(screen.getByRole("button", { name: "Add" }), { button: 0 });
    const menu = await screen.findByRole("menu");
    expect(within(menu).getByText("Files and images")).toBeInTheDocument();
    expect(within(menu).queryByText(/goal|plan mode|side chat|workflow/i)).toBeNull();
  });

  it("offers only typing until Otto's session exists", () => {
    renderWithOtto(<Harness sessionId={null} />);

    expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
    expect(screen.queryByTestId("host-badge")).toBeNull();
    expect(screen.queryByTestId("model-picker")).toBeNull();
    expect(screen.getByLabelText("Message Otto")).toBeEnabled();
  });

  it("attaches images only, and sends them with the text on Enter", async () => {
    const onSend = vi.fn();
    renderWithOtto(<Harness onSend={onSend} />);
    const image = png();

    chooseFiles([image, new File(["%PDF"], "spec.pdf", { type: "application/pdf" })]);

    expect(toast.error).toHaveBeenCalledWith(OTTO_IMAGES_ONLY_MESSAGE);
    expect(await screen.findByAltText("board.png")).toBeInTheDocument();
    expect(screen.queryByText("spec.pdf")).toBeNull();

    await userEvent.type(screen.getByLabelText("Message Otto"), "What's on this board?{Enter}");
    expect(onSend).toHaveBeenCalledWith("What's on this board?", [image]);
  });

  it("attaches a pasted image and can send it on its own", async () => {
    const onSend = vi.fn();
    renderWithOtto(<Harness onSend={onSend} />);
    const image = png();

    fireEvent.paste(screen.getByLabelText("Message Otto"), {
      clipboardData: {
        files: [image],
        items: [{ kind: "file", getAsFile: () => image }],
        types: ["Files"],
        getData: () => "",
      },
    });

    expect(await screen.findByAltText("board.png")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledWith("", [image]));
  });
});
