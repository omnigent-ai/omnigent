import { afterEach, expect, it, vi } from "vitest";
import { useChatStore } from "@/store/chatStore";
import { ModelFollowUpError, changeSessionModel } from "./changeSessionModel";

const initial = useChatStore.getState();
afterEach(() => useChatStore.setState(initial, true));

it("clears effort for Fusion and turns off routing after a successful pick", async () => {
  const setModel = vi.fn().mockResolvedValue(undefined);
  const setEffort = vi.fn().mockResolvedValue(undefined);
  const setCostControlMode = vi.fn().mockResolvedValue(undefined);
  useChatStore.setState({ conversationId: "one", setModel, setEffort, setCostControlMode });
  await changeSessionModel("fusion-a-sidekick-b", {
    modelPickerKind: "devin",
    selectedEffort: "high",
    codexModelOptions: [],
    costRoutingEligible: true,
    routingOn: true,
  });
  expect(setModel).toHaveBeenCalledWith("fusion-a-sidekick-b", { expectConfirmation: false });
  expect(setEffort).toHaveBeenCalledWith(null);
  expect(setCostControlMode).toHaveBeenCalledWith("off");
});

it("does not clear effort or routing in another session when a model change settles late", async () => {
  let finish!: () => void;
  const setModel = vi.fn(
    () =>
      new Promise<void>((resolve) => {
        finish = resolve;
      }),
  );
  const setEffort = vi.fn().mockResolvedValue(undefined);
  const setCostControlMode = vi.fn().mockResolvedValue(undefined);
  useChatStore.setState({ conversationId: "one", setModel, setEffort, setCostControlMode });
  const pending = changeSessionModel("fusion-a-sidekick-b", {
    modelPickerKind: "devin",
    selectedEffort: "high",
    codexModelOptions: [],
    costRoutingEligible: true,
    routingOn: true,
  });
  useChatStore.setState({ conversationId: "two" });
  finish();
  await expect(pending).resolves.toBeUndefined();
  expect(setEffort).not.toHaveBeenCalled();
  expect(setCostControlMode).not.toHaveBeenCalled();
});

it("clears a codex effort the new model's ladder drops, and skips it for a supplied one", async () => {
  const setModel = vi.fn().mockResolvedValue(undefined);
  const setEffort = vi.fn().mockResolvedValue(undefined);
  useChatStore.setState({ conversationId: "one", setModel, setEffort });
  const codexModelOptions = [
    { id: "big", supportedReasoningEfforts: [{ reasoningEffort: "xhigh" }] },
  ];
  await changeSessionModel("big", {
    modelPickerKind: "codex",
    selectedEffort: "high",
    codexModelOptions,
    costRoutingEligible: false,
    routingOn: false,
  });
  expect(setEffort).toHaveBeenCalledWith(null);
  await changeSessionModel("big", {
    modelPickerKind: "codex",
    selectedEffort: "high",
    codexModelOptions,
    costRoutingEligible: false,
    routingOn: false,
    nextEffort: "xhigh",
  });
  expect(setEffort).toHaveBeenCalledTimes(1);
});

it("scopes a targeted pick to its session", async () => {
  const setModel = vi.fn().mockResolvedValue(undefined);
  const setEffort = vi.fn().mockResolvedValue(undefined);
  const setCostControlMode = vi.fn().mockResolvedValue(undefined);
  useChatStore.setState({ conversationId: "one", setModel, setEffort, setCostControlMode });
  await changeSessionModel("big", {
    sessionId: "cell",
    modelPickerKind: "claude",
    selectedEffort: null,
    codexModelOptions: [],
    costRoutingEligible: true,
    routingOn: true,
  });
  // The claude family confirms through the runner, and the follow-ups stay
  // scoped to the targeted session.
  expect(setModel).toHaveBeenCalledWith("big", {
    expectConfirmation: true,
    sessionId: "cell",
  });
  expect(setCostControlMode).toHaveBeenCalledWith("off", "cell");
  expect(setEffort).not.toHaveBeenCalled();
});

it.each(["claude", "codex"] as const)(
  "asks the %s runner to confirm the pick",
  async (modelPickerKind) => {
    const setModel = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ conversationId: "one", setModel });
    await changeSessionModel("m", {
      modelPickerKind,
      selectedEffort: null,
      codexModelOptions: [],
      costRoutingEligible: false,
      routingOn: false,
    });
    expect(setModel).toHaveBeenCalledWith("m", { expectConfirmation: true });
  },
);

it("skips the runner confirmation for a launch preview's pick", async () => {
  const setModel = vi.fn().mockResolvedValue(undefined);
  useChatStore.setState({ conversationId: "one", setModel });
  await changeSessionModel("m", {
    modelPickerKind: "claude",
    selectedEffort: null,
    codexModelOptions: [],
    costRoutingEligible: false,
    routingOn: false,
    modelsFromLaunchPreview: true,
  });
  expect(setModel).toHaveBeenCalledWith("m", { expectConfirmation: false });
});

it("tries routing off even when the effort reset refuses, reporting both", async () => {
  const setModel = vi.fn().mockResolvedValue(undefined);
  const setEffort = vi.fn().mockRejectedValue(new Error("Effort refused"));
  const setCostControlMode = vi.fn().mockRejectedValue(new Error("Routing refused"));
  useChatStore.setState({ conversationId: "one", setModel, setEffort, setCostControlMode });
  const outcome = await changeSessionModel("fusion-a-sidekick-b", {
    modelPickerKind: "devin",
    selectedEffort: "high",
    codexModelOptions: [],
    costRoutingEligible: true,
    routingOn: true,
  }).then(
    () => null,
    (error: unknown) => error,
  );
  expect(outcome).toBeInstanceOf(ModelFollowUpError);
  expect((outcome as ModelFollowUpError).message).toBe(
    "The model applied, but clearing the effort and turning routing off failed.",
  );
  expect(setCostControlMode).toHaveBeenCalledOnce();
});

it("reports the effort refusal alone when routing off lands", async () => {
  const setModel = vi.fn().mockResolvedValue(undefined);
  const setEffort = vi.fn().mockRejectedValue(new Error("Effort refused"));
  const setCostControlMode = vi.fn().mockResolvedValue(undefined);
  useChatStore.setState({ conversationId: "one", setModel, setEffort, setCostControlMode });
  const outcome = await changeSessionModel("fusion-a-sidekick-b", {
    modelPickerKind: "devin",
    selectedEffort: "high",
    codexModelOptions: [],
    costRoutingEligible: true,
    routingOn: true,
  }).then(
    () => null,
    (error: unknown) => error,
  );
  expect(outcome).toBeInstanceOf(ModelFollowUpError);
  expect((outcome as ModelFollowUpError).message).toBe(
    "The model applied, but clearing the effort failed.",
  );
  expect(setCostControlMode).toHaveBeenCalledOnce();
});

it("reports a refused follow-up without losing the applied model", async () => {
  const setModel = vi.fn().mockResolvedValue(undefined);
  const setEffort = vi.fn().mockRejectedValue(new Error("Effort refused"));
  const setCostControlMode = vi.fn().mockResolvedValue(undefined);
  useChatStore.setState({ conversationId: "one", setModel, setEffort, setCostControlMode });
  await expect(
    changeSessionModel("fusion-a-sidekick-b", {
      modelPickerKind: "devin",
      selectedEffort: "high",
      codexModelOptions: [],
      costRoutingEligible: false,
      routingOn: false,
    }),
  ).rejects.toThrow(ModelFollowUpError);
  expect(setModel).toHaveBeenCalledOnce();
});

it("does not report landed follow-ups when the session changes before routing turns off", async () => {
  let settleEffort!: () => void;
  const setModel = vi.fn().mockResolvedValue(undefined);
  const setEffort = vi.fn(
    () =>
      new Promise<void>((resolve) => {
        settleEffort = resolve;
      }),
  );
  const setCostControlMode = vi.fn().mockResolvedValue(undefined);
  useChatStore.setState({ conversationId: "one", setModel, setEffort, setCostControlMode });
  const pending = changeSessionModel("fusion-a-sidekick-b", {
    modelPickerKind: "devin",
    selectedEffort: "high",
    codexModelOptions: [],
    costRoutingEligible: true,
    routingOn: true,
  });
  // Let the model write land and the effort ask start before moving sessions.
  await vi.waitFor(() => expect(setEffort).toHaveBeenCalled());
  useChatStore.setState({ conversationId: "two" });
  settleEffort();
  await expect(pending).resolves.toBeUndefined();
  expect(setCostControlMode).not.toHaveBeenCalled();
});
