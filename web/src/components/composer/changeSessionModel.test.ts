import { afterEach, expect, it, vi } from "vitest";
import { useChatStore } from "@/store/chatStore";
import { changeSessionModel } from "./changeSessionModel";

const initial = useChatStore.getState();
afterEach(() => useChatStore.setState(initial, true));

it("clears effort for Fusion and turns off routing after a successful pick", async () => {
  const setModel = vi.fn().mockResolvedValue(undefined);
  const setEffort = vi.fn().mockResolvedValue(undefined);
  const setCostControlMode = vi.fn().mockResolvedValue(undefined);
  useChatStore.setState({ conversationId: "one", setModel, setEffort, setCostControlMode });
  await expect(
    changeSessionModel("fusion-a-sidekick-b", {
      modelPickerKind: "devin",
      selectedEffort: "high",
      codexModelOptions: [],
      costRoutingEligible: true,
      routingOn: true,
    }),
  ).resolves.toBe(true);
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
  await expect(pending).resolves.toBe(false);
  expect(setEffort).not.toHaveBeenCalled();
  expect(setCostControlMode).not.toHaveBeenCalled();
});

it("keeps a model change applied when a follow-up refuses, as the picker's apply does", async () => {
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
  ).resolves.toBe(false);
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
  await expect(pending).resolves.toBe(false);
  expect(setCostControlMode).not.toHaveBeenCalled();
});
