import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type * as AgentLabels from "@/lib/agentLabels";
import type { NativeModelOption, Session } from "@/lib/types";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { useSessionPickerInputs } from "./sessionPickerInputs";

// The catalog lookups are network queries. Each test sets the probe's answer, and the
// harness the hook asked it for is recorded here.
const hostProbe = vi.hoisted(() => ({
  options: undefined as NativeModelOption[] | undefined,
  harness: "",
  isError: false,
  isFetching: false,
  isFetched: false,
  refetch: vi.fn(),
}));
vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: undefined }),
  useHostModelOptions: (_hostId: string | null, harness: string) => {
    hostProbe.harness = harness;
    return {
      data: hostProbe.options,
      isError: hostProbe.isError,
      isFetching: hostProbe.isFetching,
      isFetched: hostProbe.isFetched,
      refetch: hostProbe.refetch,
    };
  },
}));
vi.mock("@/lib/agentLabels", async (importOriginal) => ({
  ...(await importOriginal<typeof AgentLabels>()),
  useHarnessEffortFamilies: () => ({}),
}));

const initialState = useChatStore.getState();

function codexModel(id: string, effort: string): NativeModelOption {
  return { id, supportedReasoningEfforts: [{ reasoningEffort: effort }] };
}
const ACTIVE_OPTIONS = [codexModel("gpt-active", "low")];
const CELL_OPTIONS = [codexModel("gpt-cell", "high")];

afterEach(() => {
  cleanup();
  conversationRegistry.clear();
  useChatStore.setState(initialState, true);
  hostProbe.options = undefined;
  hostProbe.harness = "";
  hostProbe.isError = false;
  hostProbe.isFetching = false;
  hostProbe.isFetched = false;
  hostProbe.refetch.mockReset();
});

it("reads a background session's options and model, not the active conversation's", () => {
  useChatStore.setState({
    conversationId: "active",
    codexModelOptions: ACTIVE_OPTIONS,
    llmModel: "gpt-active",
  });
  conversationRegistry.acquire("cell").setState({
    codexModelOptions: CELL_OPTIONS,
    llmModel: "gpt-cell",
  });
  const session = {
    id: "cell",
    harness: "codex-native",
    labels: {},
    agentName: null,
    parentSessionId: null,
  } as unknown as Session;

  const { result } = renderHook(() => useSessionPickerInputs("cell", session));

  expect(result.current.modelPickerKind).toBe("codex");
  expect(result.current.modelLabelOptions).toBe(CELL_OPTIONS);
  expect(result.current.effortLevels).toEqual(["high"]);
});

it("uses the launch preview only while the active conversation has no catalog", () => {
  const PREVIEW = [codexModel("gpt-preview", "medium")];
  useChatStore.setState({ conversationId: "active", codexModelOptions: [] });
  // One mounted consumer, so the catalog's arrival is seen as a live switch.
  const { result } = renderHook(() =>
    useSessionPickerInputs(undefined, null, { launchPreviewOptions: PREVIEW }),
  );
  expect(result.current.codexModelOptions).toBe(PREVIEW);
  expect(result.current.modelsFromLaunchPreview).toBe(true);

  act(() => useChatStore.setState({ codexModelOptions: ACTIVE_OPTIONS }));
  expect(result.current.codexModelOptions).toBe(ACTIVE_OPTIONS);
  expect(result.current.modelsFromLaunchPreview).toBe(false);
});

it("prefers the host's probed catalog over the launch preview, unless the session is configured", () => {
  const PROBED = [codexModel("gpt-probed", "xhigh")];
  const PREVIEW = [codexModel("gpt-preview", "medium")];
  hostProbe.options = PROBED;
  useChatStore.setState({ conversationId: "active", codexModelOptions: [] });
  const session = {
    id: "active",
    hostId: "host-1",
    harness: "codex-native",
    labels: {},
    agentName: null,
    parentSessionId: null,
  } as unknown as Session;

  const { result } = renderHook(() =>
    useSessionPickerInputs(undefined, session, { launchPreviewOptions: PREVIEW }),
  );
  expect(hostProbe.harness).toBe("codex-native");
  expect(result.current.codexModelOptions).toBe(PROBED);
  expect(result.current.modelsFromLaunchPreview).toBe(false);

  const configured = renderHook(() =>
    useSessionPickerInputs(
      undefined,
      { ...session, inferenceConfigured: true },
      {
        launchPreviewOptions: PREVIEW,
      },
    ),
  );
  expect(configured.result.current.codexModelOptions).toBe(
    useChatStore.getState().codexModelOptions,
  );
});

it("exposes the active host catalog's loading, failure, and retry", async () => {
  useChatStore.setState({ conversationId: "active", codexModelOptions: [] });
  const session = {
    id: "active",
    hostId: "host-1",
    harness: "codex-native",
    labels: {},
  } as Session;
  const { result, rerender } = renderHook(() => useSessionPickerInputs(undefined, session));
  expect(result.current.modelCatalogStatus).toBe("loading");
  hostProbe.isError = true;
  hostProbe.isFetched = true;
  rerender();
  expect(result.current.modelCatalogStatus).toBe("error");
  // A user-initiated retry reads as loading while it runs, then settles back
  // into the probe's state; a retry without cached data stays failed.
  let settleRetry!: () => void;
  hostProbe.refetch.mockImplementationOnce(
    () =>
      new Promise<void>((resolve) => {
        settleRetry = resolve;
      }),
  );
  hostProbe.isFetching = true;
  act(() => result.current.onRetryModelCatalog?.());
  expect(hostProbe.refetch).toHaveBeenCalledOnce();
  rerender();
  expect(result.current.modelCatalogStatus).toBe("loading");
  hostProbe.isFetching = false;
  hostProbe.isError = false;
  await act(async () => settleRetry());
  rerender();
  expect(result.current.modelCatalogStatus).toBe("error");
  hostProbe.isError = true;
  rerender();
  expect(result.current.modelCatalogStatus).toBe("error");
  // A background fetch that fails again never flips the error back to loading.
  hostProbe.isFetching = true;
  rerender();
  expect(result.current.modelCatalogStatus).toBe("error");
  hostProbe.isFetching = false;
  hostProbe.isError = false;
  hostProbe.options = [];
  rerender();
  expect(result.current.modelCatalogStatus).toBe("ready");
  hostProbe.isError = true;
  rerender();
  expect(result.current.modelCatalogStatus).toBe("error");
  hostProbe.isError = false;
  hostProbe.options = ACTIVE_OPTIONS;
  rerender();
  expect(result.current.modelCatalogStatus).toBe("ready");
  // A failing probe never hides a catalog the session already has.
  hostProbe.isError = true;
  hostProbe.isFetching = true;
  rerender();
  expect(result.current.modelCatalogStatus).toBe("ready");
  expect(result.current.codexModelOptions).toEqual(ACTIVE_OPTIONS);
});

it("only exposes retry for an applicable host probe", () => {
  useChatStore.setState({ conversationId: "active", codexModelOptions: [] });
  const session = {
    id: "active",
    hostId: "host-1",
    harness: "codex-native",
    labels: {},
    inferenceConfigured: true,
  } as Session;
  const { result } = renderHook(() => useSessionPickerInputs(undefined, session));
  expect(result.current.modelCatalogStatus).toBe("ready");
  expect(result.current.onRetryModelCatalog).toBeUndefined();
});
