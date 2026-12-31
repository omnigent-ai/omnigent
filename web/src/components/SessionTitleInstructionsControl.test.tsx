import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import { MemoryRouter } from "react-router-dom";

import {
  DefaultSystemPromptControl,
  SessionTitleInstructionsControl,
} from "./SessionTitleInstructionsControl";
import { supersededWriteError } from "@/lib/supersededWrite";
import {
  getDefaultSystemPrompt,
  getSessionTitleInstructions,
  saveDefaultSystemPrompt,
  saveSessionTitleInstructions,
} from "@/lib/sessionTitleInstructionsApi";

vi.mock("@/lib/sessionTitleInstructionsApi", () => ({
  getSessionTitleInstructions: vi.fn(),
  saveSessionTitleInstructions: vi.fn(),
  getDefaultSystemPrompt: vi.fn(),
  saveDefaultSystemPrompt: vi.fn(),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

const getMock = vi.mocked(getSessionTitleInstructions);
const saveMock = vi.mocked(saveSessionTitleInstructions);
const promptGetMock = vi.mocked(getDefaultSystemPrompt);
const promptSaveMock = vi.mocked(saveDefaultSystemPrompt);

function renderControl() {
  // The row reveals itself from the URL hash, so it renders under a router.
  return render(<SessionTitleInstructionsControl />, {
    wrapper: ({ children }) => <MemoryRouter>{children}</MemoryRouter>,
  });
}

function renderPromptControl() {
  return render(<DefaultSystemPromptControl />, {
    wrapper: ({ children }) => <MemoryRouter>{children}</MemoryRouter>,
  });
}

async function loadedInput(): Promise<HTMLTextAreaElement> {
  const input = await screen.findByTestId("session-title-instructions-input");
  await waitFor(() => expect(input).toBeEnabled());
  return input as HTMLTextAreaElement;
}

beforeEach(() => {
  getMock.mockResolvedValue({ instructions: null, max_chars: 4000 });
  saveMock.mockImplementation(async (instructions) => ({
    instructions: instructions?.trim() || null,
    max_chars: 4000,
  }));
  promptGetMock.mockResolvedValue({ instructions: null, max_chars: 8000 });
  promptSaveMock.mockImplementation(async (instructions) => ({
    instructions: instructions?.trim() || null,
    max_chars: 8000,
  }));
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("SessionTitleInstructionsControl", () => {
  it("shows the saved instructions and their length", async () => {
    getMock.mockResolvedValue({ instructions: "Start with the ticket id.", max_chars: 4000 });
    renderControl();

    expect(await loadedInput()).toHaveValue("Start with the ticket id.");
    expect(screen.getByTestId("session-title-instructions-status")).toHaveTextContent(
      "25 / 4000 characters",
    );
    expect(screen.getByTestId("session-title-instructions-save")).toBeDisabled();
  });

  it("saves trimmed instructions and confirms", async () => {
    renderControl();
    const input = await loadedInput();

    fireEvent.change(input, { target: { value: "  Use French titles.  " } });
    fireEvent.click(screen.getByTestId("session-title-instructions-save"));

    await waitFor(() => expect(saveMock).toHaveBeenCalledWith("Use French titles."));
    await waitFor(() => expect(input).toHaveValue("Use French titles."));
    expect(toast.success).toHaveBeenCalledWith("Title instructions saved");
    expect(screen.getByTestId("session-title-instructions-save")).toBeDisabled();
  });

  it("says nothing when a newer save replaced this one while it waited out a rate limit", async () => {
    saveMock.mockRejectedValueOnce(supersededWriteError());
    renderControl();
    const input = await loadedInput();

    fireEvent.change(input, { target: { value: "Use French titles." } });
    fireEvent.click(screen.getByTestId("session-title-instructions-save"));

    await waitFor(() => expect(saveMock).toHaveBeenCalledWith("Use French titles."));
    await waitFor(() =>
      expect(screen.getByTestId("session-title-instructions-save")).toBeEnabled(),
    );
    expect(toast.error).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();
  });

  it("clears saved instructions", async () => {
    getMock.mockResolvedValue({ instructions: "Use French titles.", max_chars: 4000 });
    renderControl();
    const input = await loadedInput();

    fireEvent.click(screen.getByTestId("session-title-instructions-clear"));

    await waitFor(() => expect(saveMock).toHaveBeenCalledWith(null));
    await waitFor(() => expect(input).toHaveValue(""));
    expect(toast.success).toHaveBeenCalledWith("Title instructions cleared");
    expect(screen.queryByTestId("session-title-instructions-clear")).toBeNull();
  });

  it("blocks saving past the server limit", async () => {
    getMock.mockResolvedValue({ instructions: null, max_chars: 10 });
    renderControl();
    const input = await loadedInput();

    fireEvent.change(input, { target: { value: "x".repeat(11) } });

    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByTestId("session-title-instructions-status")).toHaveTextContent(
      "11 / 10 characters — shorten to save",
    );
    expect(screen.getByTestId("session-title-instructions-save")).toBeDisabled();
  });

  it("counts an emoji as one character, like the server", async () => {
    getMock.mockResolvedValue({ instructions: null, max_chars: 10 });
    renderControl();
    const input = await loadedInput();

    fireEvent.change(input, { target: { value: "🚀".repeat(10) } });

    expect(input).not.toHaveAttribute("aria-invalid");
    expect(screen.getByTestId("session-title-instructions-status")).toHaveTextContent(
      "10 / 10 characters",
    );
    expect(screen.getByTestId("session-title-instructions-save")).toBeEnabled();
  });

  it("keeps the draft and reports a failed save", async () => {
    saveMock.mockRejectedValue(new Error("server unavailable"));
    renderControl();
    const input = await loadedInput();

    fireEvent.change(input, { target: { value: "Use French titles." } });
    fireEvent.click(screen.getByTestId("session-title-instructions-save"));

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "Couldn't save title instructions: server unavailable",
      ),
    );
    expect(input).toHaveValue("Use French titles.");
    expect(screen.getByTestId("session-title-instructions-save")).toBeEnabled();
  });

  it("keeps Clear disabled while the draft has unsaved edits", async () => {
    getMock.mockResolvedValue({ instructions: "Start with the ticket id.", max_chars: 4000 });
    renderControl();
    const input = await loadedInput();
    const clear = screen.getByTestId("session-title-instructions-clear");
    expect(clear).toBeEnabled();

    fireEvent.change(input, { target: { value: "Use French titles." } });
    expect(clear).toBeDisabled();
    fireEvent.click(clear);
    expect(saveMock).not.toHaveBeenCalled();
    expect(input).toHaveValue("Use French titles.");

    fireEvent.change(input, { target: { value: "Start with the ticket id." } });
    expect(clear).toBeEnabled();
  });

  it("reports a failed load and retries", async () => {
    getMock.mockRejectedValueOnce(new Error("offline"));
    renderControl();

    expect(await screen.findByText("Couldn't load your title instructions.")).toBeVisible();
    expect(screen.getByTestId("session-title-instructions-input")).toBeDisabled();
    expect(screen.queryByTestId("session-title-instructions-save")).toBeNull();

    fireEvent.click(screen.getByTestId("session-title-instructions-retry"));

    await loadedInput();
    expect(getMock).toHaveBeenCalledTimes(2);
  });

  it("still confirms a save that finishes after the user leaves Settings", async () => {
    let finishSave: (value: { instructions: string; max_chars: number }) => void = () => {};
    saveMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishSave = resolve;
        }),
    );
    const view = renderControl();
    fireEvent.change(await loadedInput(), { target: { value: "Use French titles." } });
    fireEvent.click(screen.getByTestId("session-title-instructions-save"));
    await waitFor(() => expect(saveMock).toHaveBeenCalledTimes(1));

    view.unmount();
    finishSave({ instructions: "Use French titles.", max_chars: 4000 });

    await waitFor(() =>
      expect(vi.mocked(toast.success)).toHaveBeenCalledWith("Title instructions saved"),
    );
  });
});

describe("DefaultSystemPromptControl", () => {
  it("loads and saves through the default system prompt's own endpoints", async () => {
    promptGetMock.mockResolvedValue({ instructions: "Run the tests.", max_chars: 8000 });
    renderPromptControl();

    const input = (await screen.findByTestId("default-system-prompt-input")) as HTMLTextAreaElement;
    await waitFor(() => expect(input).toBeEnabled());
    expect(input).toHaveValue("Run the tests.");

    fireEvent.change(input, { target: { value: "  Check the types.  " } });
    fireEvent.click(screen.getByTestId("default-system-prompt-save"));

    await waitFor(() => expect(promptSaveMock).toHaveBeenCalledWith("Check the types."));
    await waitFor(() => expect(input).toHaveValue("Check the types."));
    expect(toast.success).toHaveBeenCalledWith("Default system prompt saved");
    expect(getMock).not.toHaveBeenCalled();
    expect(saveMock).not.toHaveBeenCalled();
  });
});
