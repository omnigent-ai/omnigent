import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { MaestroIcon } from "@/components/icons/MaestroIcon";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import {
  chooseSettingValue,
  expectSetting,
  registeredPaletteCommands,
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
function renderOpenSessionPicker(paletteSettingsSource?: string) {
  return render(openSessionPicker(paletteSettingsSource));
}

function openSessionPicker(paletteSettingsSource?: string) {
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
          codexModelOptions={OPTIONS}
          modelLabelOptions={OPTIONS}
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

function renderPicker(overrides: Partial<ComponentProps<typeof SessionHarnessPicker>> = {}) {
  return render(
    <TooltipProvider>
      <SessionHarnessPicker
        sessionId="cell"
        busy={false}
        busyRef={{ current: false }}
        setBusy={() => {}}
        agentName="maestro"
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
        {...overrides}
      />
    </TooltipProvider>,
  );
}

it.each(["native", "provided", "bound", "fork"])(
  "shows and changes the given session, not the active conversation (custom identity: %s)",
  async (customIdentity) => {
    useChatStore.setState({ conversationId: "active", llmModel: "opus" });
    conversationRegistry.acquire("cell").setState({
      sessionHarness: "claude-native",
      llmModel: "sonnet",
      sessionReasoningEffort: "high",
      costControlModeOverride: "on",
    });
    const store = useChatStore.getState();
    const setModel = vi.spyOn(store, "setModel").mockResolvedValue();
    const setEffort = vi.spyOn(store, "setEffort").mockResolvedValue();
    const setCostControlMode = vi.spyOn(store, "setCostControlMode").mockResolvedValue();
    renderPicker({
      agentIcon: customIdentity === "provided" ? <MaestroIcon /> : undefined,
      agentName:
        customIdentity === "native"
          ? null
          : customIdentity === "fork"
            ? "maestro (fork session-a)"
            : "maestro",
    });
    const openMenu = () => {
      fireEvent.keyDown(screen.getByTestId("composer-config-gear"), { key: "ArrowDown" });
      expect(screen.getByTestId("composer-agent-edit")).toHaveTextContent(
        customIdentity === "native" ? "Claude Code" : "Maestro",
      );
      if (customIdentity !== "native")
        expect(screen.getByTestId("composer-agent-edit")).not.toHaveTextContent("Claude Code");
      fireEvent.click(screen.getByTestId("composer-agent-edit"));
    };

    expect(screen.getByTestId("composer-config-gear")).toHaveTextContent("Smart Routing");
    expect(
      screen
        .getByTestId("composer-config-gear")
        .querySelector(
          customIdentity !== "native"
            ? '[data-agent-icon="maestro"]'
            : '[data-harness-icon="claude"]',
        ),
    ).not.toBeNull();
    if (customIdentity !== "native")
      expect(
        screen.getByTestId("composer-config-gear").querySelector("[data-harness-icon]"),
      ).toBeNull();
    openMenu();
    fireEvent.click(screen.getByTestId("composer-agent-model-opus"));
    // Picking a model with routing on also turns this session's routing off.
    await waitFor(() => expect(setCostControlMode).toHaveBeenCalledWith("off", "cell"));
    expect(setModel).toHaveBeenCalledWith("opus", { expectConfirmation: true, sessionId: "cell" });

    act(() => conversationRegistry.peek("cell")!.setState({ costControlModeOverride: null }));
    expect(screen.getByTestId("composer-config-gear")).toHaveTextContent("Sonnet");
    expect(screen.getByTestId("composer-config-gear")).toHaveTextContent("High");
    expect(screen.getByTestId("composer-config-gear")).not.toHaveTextContent("Claude Code");
    openMenu();
    fireEvent.click(screen.getByTestId("composer-agent-effort-high"));
    await waitFor(() => expect(setEffort).toHaveBeenCalledWith("high", "cell"));

    act(() =>
      conversationRegistry.peek("cell")!.setState({ sessionReasoningEffort: null, llmModel: null }),
    );
    expect(screen.getByTestId("composer-config-gear")).toHaveTextContent("Default model");
    expect(screen.getByTestId("composer-config-gear")).toHaveTextContent("Default");
    expect(screen.getByTestId("composer-config-gear")).not.toHaveTextContent("Claude Code");
  },
);

it.each([undefined, "cell"])(
  "resolves Codex model and inherited effort consistently without changing settings (scope: %s)",
  async (sessionId) => {
    const options = [
      {
        id: "model_reported",
        displayName: "Reported model",
        isDefault: true,
        defaultReasoningEffort: "medium",
        supportedReasoningEfforts: [{ reasoningEffort: "medium" }, { reasoningEffort: "max" }],
      },
      {
        id: "model_saved",
        displayName: "Saved model",
        defaultReasoningEffort: "low",
        supportedReasoningEfforts: [{ reasoningEffort: "low" }, { reasoningEffort: "high" }],
      },
    ];
    useChatStore.setState({ conversationId: "active", llmModel: "unrelated" });
    const target = sessionId === undefined ? useChatStore : conversationRegistry.acquire(sessionId);
    target.setState({
      sessionHarness: "codex-native",
      llmModel: null,
      sessionModelOverride: "model_saved",
      sessionReasoningEffort: null,
    });
    const setModel = vi.spyOn(useChatStore.getState(), "setModel").mockResolvedValue();
    const setEffort = vi.spyOn(useChatStore.getState(), "setEffort").mockResolvedValue();
    renderPicker({
      sessionId,
      harnessLabel: "Codex",
      modelPickerKind: "codex",
      codexModelOptions: options,
      modelLabelOptions: [], // The host catalog can arrive before the session's own catalog.
    });
    const trigger = screen.getByTestId("composer-config-gear");
    expect(trigger).toHaveTextContent("Saved model");
    expect(trigger).toHaveTextContent("Low");
    expect(trigger).not.toHaveTextContent("Default");
    fireEvent.focus(trigger);
    expect(await screen.findByTestId("composer-config-gear-tooltip")).toHaveTextContent(
      "Low (model default)",
    );
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    fireEvent.click(screen.getByTestId("composer-agent-edit"));
    expect(screen.getByTestId("composer-agent-model-summary")).toHaveTextContent("Saved model");
    expect(screen.getByTestId("composer-agent-effort-low")).toHaveAttribute("aria-checked", "true");
    expect(setModel).not.toHaveBeenCalled();
    expect(setEffort).not.toHaveBeenCalled();
    expect(target.getState().sessionReasoningEffort).toBeNull();

    act(() => target.setState({ llmModel: "model_reported", sessionReasoningEffort: "max" }));
    expect(trigger).toHaveTextContent("Reported model");
    expect(trigger).toHaveTextContent("Max");
    expect(trigger).not.toHaveTextContent("Saved model");
    expect(screen.getByTestId("composer-agent-effort-max")).toHaveAttribute("aria-checked", "true");

    act(() =>
      target.setState({ llmModel: null, sessionModelOverride: null, sessionReasoningEffort: null }),
    );
    // The catalog's global default is not evidence of this session's selection.
    expect(trigger).not.toHaveTextContent("Reported model");
    expect(trigger).not.toHaveTextContent("Medium");
  },
);
