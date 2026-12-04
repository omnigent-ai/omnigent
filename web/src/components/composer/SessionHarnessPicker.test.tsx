import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { toast } from "sonner";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import {
  chooseSettingValue,
  expectSetting,
  registeredPaletteCommands,
  settingIn,
} from "@/test/paletteCommands";
import type * as SectionSettingsModule from "./composerSectionSettings";
import { SessionHarnessPicker } from "./SessionHarnessPicker";

// Records each render of the ⌘K settings, so a picker without a source can prove it never mounts them.
const settingsRenders = vi.hoisted(() => ({ count: 0 }));
vi.mock("./composerSectionSettings", async (importOriginal) => {
  const original = await importOriginal<typeof SectionSettingsModule>();
  return {
    ...original,
    ComposerPaletteSettings: (props: ComponentProps<typeof original.ComposerPaletteSettings>) => {
      settingsRenders.count += 1;
      return original.ComposerPaletteSettings(props);
    },
  };
});

const OPTIONS = [
  { id: "opus", displayName: "Opus" },
  { id: "sonnet", displayName: "Sonnet" },
];
const initialState = useChatStore.getState();

afterEach(() => {
  cleanup();
  conversationRegistry.clear();
  vi.restoreAllMocks();
  useChatStore.setState(initialState, true);
  usePaletteCommandsStore.setState({ groups: {} });
  settingsRenders.count = 0;
});

/** The open session's picker, as ChatPage's composer renders it, with `quick_pick_palette` on. */
function renderOpenSessionPicker(
  paletteSettingsSource?: string,
  options: { id: string; displayName: string }[] = OPTIONS,
) {
  return render(openSessionPicker(paletteSettingsSource, options));
}

function openSessionPicker(
  paletteSettingsSource?: string,
  options: { id: string; displayName: string }[] = OPTIONS,
) {
  return (
    <CapabilitiesProvider
      info={{ ...FALLBACK_SERVER_INFO, features: { quick_pick_palette: true } }}
    >
      <TooltipProvider>
        <SessionHarnessPicker
          busy={false}
          busyRef={{ current: false }}
          setBusy={() => {}}
          agentName={null}
          harnessLabel="Claude Code"
          showModels
          showEffort
          effortLevels={["low", "high"]}
          modelPickerKind="claude"
          supportsModelReset={false}
          codexModelOptions={options}
          modelLabelOptions={options}
          modelLabelHostId={null}
          costRoutingEligible
          modelPickWakesSession={false}
          disabled={false}
          paletteSettingsSource={paletteSettingsSource}
        />
      </TooltipProvider>
    </CapabilitiesProvider>
  );
}

/** Markup without React's generated ids, which count every `useId` call in the tree. */
const markup = (element: HTMLElement) => element.innerHTML.replace(/:r[0-9a-z]+:/g, ":id:");

it("without a ⌘K source, mounts none of the settings and renders the same picker", () => {
  useChatStore.setState({ conversationId: "active", llmModel: "opus" });
  const { container, unmount } = renderOpenSessionPicker();
  const withoutSource = markup(container);
  expect(settingsRenders.count).toBe(0);
  expect(registeredPaletteCommands()).toEqual([]);
  unmount();

  // The settings render nothing themselves, so a source changes no markup either.
  const withSource = renderOpenSessionPicker("composer:active");
  expect(settingsRenders.count).toBeGreaterThan(0);
  expect(markup(withSource.container)).toBe(withoutSource);
});

it("keeps the same picker when a new chat's draft becomes a session and gains a ⌘K source", () => {
  useChatStore.setState({ conversationId: "active", llmModel: "opus" });
  const { container, rerender } = renderOpenSessionPicker();
  const picker = container.firstElementChild;
  expect(picker).not.toBeNull();
  rerender(openSessionPicker("composer:active"));
  expect(settingsRenders.count).toBeGreaterThan(0);
  // A remount would replace the picker's nodes and drop its open menu and focus.
  expect(container.firstElementChild).toBe(picker);
});

it("with a ⌘K source, offers Model and Reasoning Effort that change the session as the menu does", async () => {
  useChatStore.setState({ conversationId: "active", llmModel: "opus" });
  const store = useChatStore.getState();
  const setModel = vi.spyOn(store, "setModel").mockResolvedValue();
  const setEffort = vi.spyOn(store, "setEffort").mockResolvedValue();
  const setCostControlMode = vi.spyOn(store, "setCostControlMode").mockResolvedValue();
  renderOpenSessionPicker("composer:active");

  const model = expectSetting(registeredPaletteCommands(), "Model", {
    current: "Opus",
    choices: ["Smart Routing", "Opus", "Sonnet"],
  });
  await act(async () => chooseSettingValue(model, "Sonnet"));
  await waitFor(() =>
    expect(setModel).toHaveBeenCalledWith("sonnet", { expectConfirmation: true }),
  );
  await act(async () => chooseSettingValue(model, "Smart Routing"));
  await waitFor(() => expect(setCostControlMode).toHaveBeenCalledWith("on"));

  const effort = expectSetting(registeredPaletteCommands(), "Reasoning Effort", {
    choices: ["Low", "High"],
  });
  await act(async () => chooseSettingValue(effort, "High"));
  await waitFor(() => expect(setEffort).toHaveBeenCalledWith("high"));

  // ⌘K search matches real model ids, never the rows' selection keys.
  const sonnetChoice = registeredPaletteCommands()
    .find((command) => command.label === "Model")
    ?.setting?.choices.find((choice) => choice.label === "Sonnet");
  expect(sonnetChoice?.keywords).toEqual(["sonnet"]);
});

it("applies a ⌘K choice whose key survived a catalog reorder and growth", async () => {
  useChatStore.setState({ conversationId: "active", llmModel: "one" });
  const store = useChatStore.getState();
  const setModel = vi.spyOn(store, "setModel").mockResolvedValue();
  const view = renderOpenSessionPicker("composer:active", [
    { id: "one", displayName: "One" },
    { id: "one#2", displayName: "One 2" },
  ]);
  await waitFor(() =>
    expectSetting(registeredPaletteCommands(), "Model", {
      choices: ["Smart Routing", "One", "One 2"],
    }),
  );
  const staleSetting = expectSetting(registeredPaletteCommands(), "Model", {
    choices: ["Smart Routing", "One", "One 2"],
  });
  const staleKey = staleSetting.choices.find((choice) => choice.label === "One 2")?.value;
  // The catalog reorders and gains an entry; the pick's key must survive both.
  view.rerender(
    openSessionPicker("composer:active", [
      { id: "one#2", displayName: "One 2" },
      { id: "one", displayName: "One" },
      { id: "gemini", displayName: "Gemini" },
    ]),
  );
  const freshSetting = settingIn(registeredPaletteCommands(), "Model");
  const freshChoice = freshSetting.choices.find((choice) => choice.value === staleKey);
  expect(freshChoice?.label).toBe("One 2");
  await act(async () => freshSetting.choose(staleKey!));
  await waitFor(() => expect(setModel).toHaveBeenCalledWith("one#2", { expectConfirmation: true }));
});

it("toasts a refused follow-up after the model applied", async () => {
  useChatStore.setState({
    conversationId: "active",
    llmModel: "opus",
    costControlModeOverride: "on",
  });
  const toastError = vi.spyOn(toast, "error").mockImplementation(() => "");
  const store = useChatStore.getState();
  const setModel = vi.spyOn(store, "setModel").mockResolvedValue();
  const setCostControlMode = vi
    .spyOn(store, "setCostControlMode")
    .mockRejectedValue(new Error("Routing refused"));
  renderOpenSessionPicker("composer:active");
  // With routing on the pill reads Smart Routing; the pick turns it back off.
  const model = expectSetting(registeredPaletteCommands(), "Model", {
    choices: ["Smart Routing", "Opus", "Sonnet"],
  });
  await act(async () => chooseSettingValue(model, "Sonnet"));
  await waitFor(() =>
    expect(setModel).toHaveBeenCalledWith("sonnet", { expectConfirmation: true }),
  );
  // The follow-up pins its target session, even though the caller passed none.
  await waitFor(() => expect(setCostControlMode).toHaveBeenCalledWith("off", "active"));
  await waitFor(() =>
    expect(toastError).toHaveBeenCalledWith("The model applied, but turning routing off failed."),
  );
});

it("reports the staged effort the cycle dropped when routing off refuses", async () => {
  // With routing on no model row reads checked, so the first cycle stages the
  // catalog's first id: applied "sonnet", staged "opus" is a real model change.
  useChatStore.setState({
    conversationId: "active",
    llmModel: "sonnet",
    sessionReasoningEffort: "low",
    costControlModeOverride: "on",
  });
  const toastError = vi.spyOn(toast, "error").mockImplementation(() => "");
  const store = useChatStore.getState();
  const setModel = vi.spyOn(store, "setModel").mockResolvedValue();
  const setEffort = vi.spyOn(store, "setEffort").mockResolvedValue();
  vi.spyOn(store, "setCostControlMode").mockRejectedValue(new Error("Routing refused"));
  renderOpenSessionPicker("composer:active");

  const cycleKey = (code: string) =>
    fireEvent.keyDown(document.body, { code, ctrlKey: true, altKey: true });
  cycleKey("KeyM");
  // Staging a model lifts routing's hold on the effort ladder, so the second
  // keypress must really stage an effort — the preview switches sections.
  expect(within(screen.getByTestId("composer-agent-menu")).getByRole("status")).toHaveTextContent(
    "Models: Opus",
  );
  cycleKey("KeyE");
  expect(within(screen.getByTestId("composer-agent-menu")).getByRole("status")).toHaveTextContent(
    "Effort: High",
  );

  // Turning routing off refuses, so the toast names the skipped effort and none is written.
  await waitFor(
    () =>
      expect(toastError).toHaveBeenCalledWith(
        "The model applied, but turning routing off failed. The selected effort wasn't applied.",
      ),
    { timeout: 5000 },
  );
  expect(setEffort).not.toHaveBeenCalled();
  expect(setModel).toHaveBeenCalledWith("opus", { expectConfirmation: true });
});

it("shows and changes the given session, not the active conversation", async () => {
  useChatStore.setState({ conversationId: "active", llmModel: "opus" });
  conversationRegistry.acquire("cell").setState({
    sessionHarness: "claude-native",
    llmModel: "sonnet",
    costControlModeOverride: "on",
  });
  const store = useChatStore.getState();
  const setModel = vi.spyOn(store, "setModel").mockResolvedValue();
  const setEffort = vi.spyOn(store, "setEffort").mockResolvedValue();
  const setCostControlMode = vi.spyOn(store, "setCostControlMode").mockResolvedValue();
  render(
    <TooltipProvider>
      <SessionHarnessPicker
        sessionId="cell"
        busy={false}
        busyRef={{ current: false }}
        setBusy={() => {}}
        agentName={null}
        harnessLabel="Claude Code"
        showModels
        showEffort
        effortLevels={["low", "high"]}
        modelPickerKind="claude"
        supportsModelReset={false}
        codexModelOptions={OPTIONS}
        modelLabelOptions={OPTIONS}
        modelLabelHostId={null}
        costRoutingEligible
        modelPickWakesSession={false}
        disabled={false}
      />
    </TooltipProvider>,
  );
  const openMenu = () => {
    fireEvent.keyDown(screen.getByTestId("composer-config-gear"), { key: "ArrowDown" });
    fireEvent.click(screen.getByTestId("composer-agent-edit"));
  };

  expect(screen.getByTestId("composer-config-gear")).toHaveTextContent("Smart Routing");
  openMenu();
  fireEvent.click(screen.getByTestId("composer-agent-model-opus"));
  // Picking a model with routing on also turns this session's routing off.
  await waitFor(() => expect(setCostControlMode).toHaveBeenCalledWith("off", "cell"));
  expect(setModel).toHaveBeenCalledWith("opus", { expectConfirmation: true, sessionId: "cell" });

  act(() => conversationRegistry.peek("cell")!.setState({ costControlModeOverride: null }));
  expect(screen.getByTestId("composer-config-gear")).toHaveTextContent("Sonnet");
  openMenu();
  fireEvent.click(screen.getByTestId("composer-agent-effort-high"));
  await waitFor(() => expect(setEffort).toHaveBeenCalledWith("high", "cell"));
});
