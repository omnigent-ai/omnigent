import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ComponentProps } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ENTER_KEY, ESC_KEY, MOD_KEY } from "@/components/KeyboardShortcut";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useApproveHotkey } from "@/hooks/useApproveHotkey";
import { childSessionsQueryKey, type ChildSessionInfo } from "@/hooks/useChildSessions";
import { scheduledTaskKey } from "@/hooks/useScheduledTasks";
import type { ClaudeQuestion, ClaudeQuestionOption } from "@/lib/askUserQuestion";
import {
  askUserQuestionSignature,
  clearAskUserQuestionDraft,
  getAskUserQuestionDraft,
} from "@/lib/askUserQuestionDrafts";
import type { AnyBlock } from "@/lib/blocks";
import { BlockStream } from "@/lib/blockStream";
import { buildBubbles, type RenderItem } from "@/lib/renderItems";
import { getScheduledTask } from "@/lib/scheduledTasksApi";
import { parseEventLines } from "@/lib/sse";
import { useChatStore } from "@/store/chatStore";
import { ApprovalCard, ElicitationCard } from "./ApprovalCard";

// jsdom has no layout or media queries, so check the classes that set the button's
// shape: one line with the prefix shrinking first, wrapping in the narrow layout.
function expectOneLinePrefixButton(button: HTMLElement, prefix: string) {
  expect(button).toHaveClass("whitespace-nowrap");
  expect(button).not.toHaveClass("whitespace-normal");
  expect(button).not.toHaveClass("h-auto");
  const shownPrefix = within(button).getByText(prefix);
  expect(shownPrefix).toHaveClass("truncate", "min-w-0", "shrink-[1000]");
  expect(shownPrefix).toHaveClass("mobile-app:whitespace-normal", "mobile-app:break-all");
  expect(shownPrefix.parentElement).toHaveClass("min-w-0", "mobile-app:flex-wrap");
  expect(shownPrefix.parentElement).not.toHaveClass("flex-wrap");
}

afterEach(() => {
  cleanup();
});

describe("ApprovalCard — binary approve/reject", () => {
  it("renders Approve and Reject buttons when requestedSchema has no enum", () => {
    // Policy-ASK and PermissionRequest cards arrive with an empty
    // schema (binary decision). The card should render the
    // existing two-button layout.
    render(
      <ApprovalCard
        elicitationId="elic_x"
        message="Approve running rm -rf /tmp/cache?"
        phase="tool_call"
        policyName="approve_shell_commands"
        contentPreview="rm -rf /tmp/cache"
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    expect(screen.getByRole("button", { name: /approve/i })).toBeDefined();
    expect(screen.getByRole("button", { name: /reject/i })).toBeDefined();
    expect(screen.queryByTestId("approval-card-options")).toBeNull();
  });

  it("keeps pending approvals visible but non-actionable in read-only sessions", () => {
    const onSubmit = vi.fn();
    render(
      <ApprovalCard
        elicitationId="elic_read_only"
        message="Approve running rm -rf /tmp/cache?"
        phase="tool_call"
        policyName="approve_shell_commands"
        contentPreview="rm -rf /tmp/cache"
        requestedSchema={{}}
        status="pending"
        response={null}
        readOnly
        onSubmit={onSubmit}
      />,
    );

    expect(screen.getByText("Approve running rm -rf /tmp/cache?")).toBeInTheDocument();
    expect(
      screen.getByText("This session is read only, so this request can't be answered here."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  describe("the approve chord in the Approve button tooltip", () => {
    const pending = (elicitationId: string, requestedSchema: object = {}) => ({
      type: "elicitation",
      elicitationId,
      status: "pending",
      requestedSchema,
    });
    const FIELD_SCHEMA = {
      type: "object",
      properties: { branch: { type: "string" } },
      required: ["branch"],
    };

    afterEach(() => {
      useChatStore.setState({ blocks: [] });
    });

    it.each([
      {
        name: "shows on the prompt the chord approves",
        bound: true,
        blocks: [pending("elic_chord")],
        keys: [MOD_KEY, ENTER_KEY],
      },
      {
        name: "hides on an older prompt, since the chord approves the newer one",
        bound: true,
        blocks: [pending("elic_chord"), pending("elic_newer")],
        keys: [],
      },
      {
        name: "hides on an older approval behind a newer form",
        bound: true,
        blocks: [pending("elic_chord"), pending("elic_form", FIELD_SCHEMA)],
        keys: [],
      },
      {
        name: "hides where nothing binds the chord, as on the standalone approval page",
        bound: false,
        blocks: [pending("elic_chord")],
        keys: [],
      },
    ])("$name", async ({ bound, blocks, keys }) => {
      useChatStore.setState({ blocks: blocks as AnyBlock[] });
      if (bound) renderHook(() => useApproveHotkey());
      render(
        <ApprovalCard
          elicitationId="elic_chord"
          message="Approve running ls?"
          phase="tool_call"
          policyName="approve_shell_commands"
          contentPreview="ls"
          requestedSchema={{}}
          status="pending"
          response={null}
        />,
      );
      fireEvent.pointerMove(screen.getByRole("button", { name: "Approve" }), {
        pointerType: "mouse",
      });
      const tooltip = await screen.findByRole("tooltip");
      expect(tooltip).toHaveTextContent("Approve");
      const shown = Array.from(tooltip.querySelectorAll<HTMLElement>('[data-slot="kbd"]'));
      expect(shown.map((key) => key.textContent)).toEqual(keys);
    });

    it.each([
      {
        name: "the prompt Esc declines",
        blocks: [pending("elic_chord")],
        inChat: true,
        keys: [ESC_KEY],
      },
      {
        name: "an older prompt",
        blocks: [pending("elic_chord"), pending("elic_newer")],
        inChat: true,
        keys: [],
      },
      {
        name: "the prompt's copy in Inbox, where Esc leaves it pending",
        blocks: [pending("elic_chord")],
        inChat: false,
        keys: [],
      },
    ])("names Esc on the Reject button of $name only", async ({ blocks, inChat, keys }) => {
      const submitApproval = vi.fn();
      useChatStore.setState({ blocks: blocks as AnyBlock[], submitApproval });
      renderHook(() => useApproveHotkey());
      render(
        <ApprovalCard
          inChat={inChat}
          elicitationId="elic_chord"
          message="Approve running ls?"
          phase="tool_call"
          policyName="approve_shell_commands"
          contentPreview="ls"
          requestedSchema={{}}
          status="pending"
          response={null}
        />,
      );
      fireEvent.pointerMove(screen.getByRole("button", { name: "Reject" }), {
        pointerType: "mouse",
      });
      const tooltip = await screen.findByRole("tooltip");
      expect(tooltip).toHaveTextContent("Reject");
      const shown = Array.from(tooltip.querySelectorAll<HTMLElement>('[data-slot="kbd"]'));
      expect(shown.map((key) => key.textContent)).toEqual(keys);
      // Esc declines exactly when the button names it.
      fireEvent.keyDown(document.body, { key: "Escape" });
      if (keys.length > 0) expect(submitApproval).toHaveBeenCalledWith("elic_chord", "decline");
      else expect(submitApproval).not.toHaveBeenCalled();
    });
  });

  it("shows the harness name instead of the synthetic policy stamp on native prompts", () => {
    // Native-harness bridges stamp provenance ids ("claude_native_permission",
    // phase "pre_tool_use"). The card header must show the product name and
    // drop the constant phase chip — internal ids read as debug output.
    const props = {
      elicitationId: "elic_native",
      message: "Claude wants to call **Bash**",
      phase: "pre_tool_use",
      policyName: "claude_native_permission",
      contentPreview: "Bash({})",
      requestedSchema: {},
    } as const;
    const { rerender } = render(<ApprovalCard {...props} status="pending" response={null} />);
    expect(screen.getByText(/Claude Code/)).toBeDefined();
    expect(screen.queryByText(/claude_native_permission/)).toBeNull();
    expect(screen.queryByText(/pre_tool_use/)).toBeNull();

    // Same mapping on the responded pill (the state that lingers in the
    // transcript after the verdict).
    rerender(<ApprovalCard {...props} status="responded" response={{ action: "accept" }} />);
    expect(screen.getByText(/Claude Code/)).toBeDefined();
    expect(screen.queryByText(/claude_native_permission/)).toBeNull();
    // A plain tool approval has no content of its own, so the gating
    // message is the only record of WHAT was approved — it stays.
    expect(screen.getByText(/wants to call/)).toBeDefined();
  });

  it("names every native vendor, and shows no tag when the stamp names none", () => {
    // The prefix table is derived from NATIVE_CODING_AGENTS, so vendors that
    // stamp `<key>_native_permission` are covered without a per-vendor entry.
    for (const [policyName, displayName] of [
      ["kiro_native_permission", "Kiro"],
      ["qwen_native_permission", "Qwen Code"],
      ["agy_native_permission", "Antigravity"],
    ]) {
      render(
        <ApprovalCard
          elicitationId="elic_vendor"
          message="Agent wants approval to run a tool"
          phase="pre_tool_use"
          policyName={policyName}
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
        />,
      );
      expect(screen.getByText(new RegExp(displayName))).toBeDefined();
      expect(screen.queryByText(new RegExp(policyName))).toBeNull();
      cleanup();
    }

    // The generic hook's vendor-less fallback: still provenance, so the tag
    // slot stays empty rather than printing "native_permission".
    render(
      <ApprovalCard
        elicitationId="elic_vendorless"
        message="Agent wants approval to run a tool"
        phase="pre_tool_use"
        policyName="native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    expect(screen.queryByText(/native_permission/)).toBeNull();
    expect(screen.queryByText(/pre_tool_use/)).toBeNull();
  });

  it("keeps user-authored policy names and phase verbatim", () => {
    // Policy asks are gated by a policy the user wrote — its name and
    // phase tell them which rule fired, so no prettifying.
    render(
      <ApprovalCard
        elicitationId="elic_policy"
        message="Approve running rm -rf /tmp/cache?"
        phase="tool_call"
        policyName="approve_shell_commands"
        contentPreview="rm -rf /tmp/cache"
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    expect(screen.getByText(/approve_shell_commands/)).toBeDefined();
    expect(screen.getByText(/tool_call/)).toBeDefined();
  });

  it("shows a real policy name on a Genie-relayed card whose policy is not native", () => {
    render(
      <ApprovalCard
        elicitationId="elic_genie_policy"
        message="Genie wants to run pytest"
        phase="pre_tool_use"
        policyName="custom_guardrail"
        contentPreview="pytest"
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    expect(screen.getByText(/custom_guardrail/)).toBeDefined();
    expect(screen.queryByText(/· Genie/)).toBeNull();
  });

  it("names Genie by its provenance stamp, not by the message text", () => {
    render(
      <ApprovalCard
        elicitationId="elic_genie_mcp"
        message="Approve the tool call"
        phase="pre_tool_use"
        policyName="genie_native_mcp_elicitation"
        contentPreview="pytest"
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    expect(screen.getByText(/· Genie/)).toBeDefined();
    expect(screen.queryByText(/Codex/)).toBeNull();
  });

  it("names Genie, not Codex, on a command approval the Genie relay forwarded", () => {
    render(
      <ApprovalCard
        elicitationId="elic_genie_cmd"
        message="Genie wants to run **/bin/zsh -lc 'echo hi > /tmp/x'**"
        phase="codex_command_approval"
        policyName="genie_native_command_approval"
        contentPreview={JSON.stringify({ command: "/bin/zsh -lc 'echo hi > /tmp/x'" })}
        requestedSchema={{}}
        status="pending"
        response={null}
        codexCommand={{
          command: "/bin/zsh -lc 'echo hi > /tmp/x'",
          cwd: "/home/dev/project",
          reason: "Write outside the workspace.",
          execPolicyAmendment: null,
        }}
      />,
    );

    expect(screen.getByText("Genie wants to run this command.")).toBeDefined();
    expect(screen.queryByText(/Codex/)).toBeNull();
  });

  it("renders Codex command approvals from structured extras instead of raw JSON", () => {
    // Codex command approval frames carry internal correlation ids in
    // content_preview. The card should show only user-relevant command
    // details; otherwise the web prompt becomes a raw transport dump.
    render(
      <ApprovalCard
        elicitationId="elic_cmd"
        message="Codex wants to run **/bin/zsh -lc '.venv/bin/python -m pytest -q'**"
        phase="codex_command_approval"
        policyName="codex_native_command_approval"
        contentPreview={JSON.stringify({
          threadId: "thread_123",
          turnId: "turn_123",
          itemId: "item_cmd",
          commandActions: [{ type: "unknown", command: "pytest" }],
          command: "/bin/zsh -lc '.venv/bin/python -m pytest -q'",
        })}
        requestedSchema={{}}
        status="pending"
        response={null}
        codexCommand={{
          command: "/bin/zsh -lc '.venv/bin/python -m pytest -q'",
          cwd: "/Users/example/project",
          reason: "Run the focused pytest suite.",
          execPolicyAmendment: null,
        }}
      />,
    );

    expect(screen.getByText("Command approval")).toBeDefined();
    expect(screen.getByText("Codex wants to run this command.")).toBeDefined();
    expect(screen.getByText("Run the focused pytest suite.")).toBeDefined();
    expect(screen.getByText("/bin/zsh -lc '.venv/bin/python -m pytest -q'")).toBeDefined();
    expect(screen.getByText("/Users/example/project")).toBeDefined();
    expect(screen.queryByText(/thread_123/)).toBeNull();
    expect(screen.queryByText(/commandActions/)).toBeNull();
    expect(screen.queryByText(/\*\*\/bin\/zsh/)).toBeNull();
    expect(screen.getByTestId("codex-command-actions")).toBeDefined();
    expect(screen.getByRole("button", { name: /approve/i })).toBeDefined();
    expect(screen.getByRole("button", { name: /reject/i })).toBeDefined();
  });

  it("shows the exact Codex rule prefix and binds the remember choice to this request", () => {
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_cmd_policy"
        message="Codex wants to run pytest"
        phase="codex_command_approval"
        policyName="codex_native_command_approval"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        codexCommand={{
          command: ".venv/bin/python -m pytest -q",
          cwd: "/Users/example/project",
          reason: "Run the focused pytest suite.",
          execPolicyAmendment: [".venv/bin/python", "-m", "pytest"],
          requestFingerprint: "displayed-request",
        }}
      />,
    );

    const remember = screen.getByRole("button", {
      name: /approve and remember commands starting with/i,
    });
    expect(within(remember).getByText('[".venv/bin/python","-m","pytest"]')).toBeVisible();
    fireEvent.click(remember);
    expect(submitSpy).toHaveBeenCalledWith("elic_cmd_policy", "accept", {
      remember: true,
      request_fingerprint: "displayed-request",
    });
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(submitSpy).toHaveBeenLastCalledWith("elic_cmd_policy", "accept", undefined);
  });

  it("keeps a long Codex rule prefix on one line with the full prefix in the name and title", () => {
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);
    const heredoc = "ssh build-host python3.12 - <<'PY'\nimport json\nprint(json.dumps({}))\nPY";
    const prefix = JSON.stringify(["/bin/zsh", "-lc", heredoc]);

    render(
      <ApprovalCard
        elicitationId="elic_cmd_long"
        message="Codex wants to run a remote script"
        phase="codex_command_approval"
        policyName="codex_native_command_approval"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        codexCommand={{
          command: `/bin/zsh -lc "${heredoc}"`,
          cwd: null,
          reason: null,
          execPolicyAmendment: ["/bin/zsh", "-lc", heredoc],
          requestFingerprint: "long-request",
        }}
      />,
    );

    const remember = screen.getByRole("button", {
      name: `Approve and remember commands starting with ${prefix}`,
    });
    expect(remember).toHaveAttribute(
      "title",
      `Approve and remember commands starting with ${prefix}`,
    );
    expectOneLinePrefixButton(remember, prefix);
    // A long command scrolls inside the card instead of stretching the transcript.
    expect(screen.getByText(/print\(json\.dumps/, { selector: "pre" })).toHaveClass(
      "max-h-64",
      "overflow-auto",
    );
    fireEvent.click(remember);
    expect(submitSpy).toHaveBeenCalledWith("elic_cmd_long", "accept", {
      remember: true,
      request_fingerprint: "long-request",
    });
  });

  it("shows the remembered command prefix after approval", () => {
    render(
      <ApprovalCard
        elicitationId="elic_cmd_policy"
        message="Codex wants to run pytest"
        phase="codex_command_approval"
        policyName="codex_native_command_approval"
        contentPreview=""
        requestedSchema={{}}
        status="responded"
        response={{ action: "accept", content: { remember: true } }}
        codexCommand={{
          command: ".venv/bin/python -m pytest -q",
          cwd: null,
          reason: null,
          execPolicyAmendment: [".venv/bin/python", "-m", "pytest"],
        }}
      />,
    );

    expect(screen.getByText("Approved and remembered")).toBeVisible();
    // A long command and prefix scroll inside the card instead of stretching the transcript.
    expect(screen.getByText(".venv/bin/python -m pytest -q", { selector: "pre" })).toHaveClass(
      "max-h-64",
      "overflow-auto",
    );
    const prefix = screen.getByText('[".venv/bin/python","-m","pytest"]');
    expect(prefix).toBeVisible();
    // The compact JSON has no spaces, so without break-all a long prefix overflows the card.
    expect(prefix).toHaveClass("break-all", "max-h-64", "overflow-y-auto");
  });
});

describe("ApprovalCard — approve & switch to auto mode", () => {
  const props = {
    elicitationId: "elic_auto",
    message: "Claude wants to call **Bash**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'Bash({"command":"git status"})',
    requestedSchema: {},
    status: "pending" as const,
    response: null,
  };

  it.each([undefined, false])("does not offer auto mode when the hint is %s", (allowAutoMode) => {
    render(<ApprovalCard {...props} allowAutoMode={allowAutoMode} />);
    expect(screen.queryByRole("button", { name: /switch to auto mode/i })).toBeNull();
  });

  it.each([
    {
      hint: { allow_auto_mode: true },
      button: /approve & switch to auto mode/i,
      content: { allow_auto_mode: true },
    },
    {
      hint: { permission_directories: ["/worktrees/branch", "/mount/real-branch"] },
      button: /approve & allow directories for this session/i,
      content: { allow_directories: true },
    },
  ])(
    "preserves $content through parsing, reduction, and rendering",
    ({ hint, button, content }) => {
      const events = [
        ...parseEventLines([
          JSON.stringify({
            event: "response.elicitation_request",
            data: {
              type: "response.elicitation_request",
              elicitation_id: props.elicitationId,
              params: {
                mode: "form",
                message: props.message,
                phase: props.phase,
                policy_name: props.policyName,
                requestedSchema: {},
                ...hint,
              },
            },
          }),
        ]),
      ];
      const blocks = new BlockStream().reduceSync(events);
      const bubbles = buildBubbles(blocks, null);
      const bubble = bubbles[0];
      expect(bubble.kind).toBe("assistant");
      if (bubble.kind !== "assistant") throw new Error("Expected an assistant bubble");
      const item = bubble.items[0];
      expect(item.kind).toBe("elicitation");
      if (item.kind !== "elicitation") throw new Error("Expected an elicitation card");
      const submitSpy = vi.fn().mockResolvedValue(undefined);
      useChatStore.setState({ submitApproval: submitSpy });

      render(<ElicitationCard item={item} />);
      fireEvent.click(screen.getByRole("button", { name: button }));

      expect(submitSpy).toHaveBeenCalledExactlyOnceWith(props.elicitationId, "accept", content);
    },
  );

  it("keeps ordinary approval and rejection separate from the mode switch", () => {
    const onSubmit = vi.fn();
    render(<ApprovalCard {...props} allowAutoMode onSubmit={onSubmit} />);

    fireEvent.click(screen.getByRole("button", { name: /^approve$/i }));
    expect(onSubmit).toHaveBeenLastCalledWith(props.elicitationId, "accept");
    fireEvent.click(screen.getByRole("button", { name: /^reject$/i }));
    expect(onSubmit).toHaveBeenLastCalledWith(props.elicitationId, "decline");
    fireEvent.click(screen.getByRole("button", { name: /switch to auto mode/i }));
    expect(onSubmit).toHaveBeenLastCalledWith(props.elicitationId, "accept", {
      allow_auto_mode: true,
    });
  });

  it.each([
    {
      allowAllEdits: true,
      button: /accept & allow all edits/i,
      content: { allow_all_edits: true },
    },
    {
      rememberScope: { tool: "Bash" },
      button: /don't ask again for Bash/i,
      content: { remember: true },
    },
  ])("retains the narrower $button action alongside auto mode", (scope) => {
    const onSubmit = vi.fn();
    render(<ApprovalCard {...props} {...scope} allowAutoMode onSubmit={onSubmit} />);
    expect(screen.getByRole("button", { name: /switch to auto mode/i })).toBeDefined();
    fireEvent.click(screen.getByRole("button", { name: scope.button }));
    expect(onSubmit).toHaveBeenCalledExactlyOnceWith(props.elicitationId, "accept", scope.content);
  });

  it.each([
    ["accept", "Approved · auto mode"],
    ["decline", "Rejected"],
  ] as const)("shows the correct outcome for %s", (action, label) => {
    render(
      <ApprovalCard
        {...props}
        allowAutoMode
        status="responded"
        response={{ action, content: { allow_auto_mode: true } }}
      />,
    );
    expect(screen.getByText(label)).toBeDefined();
    expect(screen.queryByRole("button", { name: /switch to auto mode/i })).toBeNull();
  });
});

describe("ApprovalCard — session directory access", () => {
  const props = {
    elicitationId: "elic_directories",
    message: "Claude wants to call **Edit**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: "Edit({})",
    requestedSchema: {},
    permissionDirectories: ["/worktrees/branch", "/mount/real branch"],
    status: "pending",
    response: null,
  } as const;

  it("shows the exact directories and requires a separate click to grant session access", () => {
    const onSubmit = vi.fn();
    render(
      <ApprovalCard
        {...props}
        permissionDirectories={[...props.permissionDirectories]}
        allowAutoMode
        allowAllEdits
        rememberScope={{ tool: "Edit" }}
        onSubmit={onSubmit}
      />,
    );
    for (const directory of props.permissionDirectories) {
      expect(screen.getByText(directory, { selector: "code" })).toBeDefined();
    }
    expect(screen.queryByRole("button", { name: /switch to auto mode/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /allow all edits/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /don't ask again/i })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(onSubmit).toHaveBeenLastCalledWith(props.elicitationId, "accept");
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    expect(onSubmit).toHaveBeenLastCalledWith(props.elicitationId, "decline");
    fireEvent.click(
      screen.getByRole("button", { name: "Approve & allow directories for this session" }),
    );
    expect(onSubmit).toHaveBeenLastCalledWith(props.elicitationId, "accept", {
      allow_directories: true,
    });
  });

  it.each([
    ["accept", true, true, "Approved · directory access for this session"],
    ["accept", false, true, "Approved"],
    ["decline", true, true, "Rejected"],
    ["accept", true, false, "Approved"],
  ] as const)("shows %s with consent %s and scope %s", (action, consent, hasScope, label) => {
    render(
      <ApprovalCard
        {...props}
        permissionDirectories={hasScope ? [...props.permissionDirectories] : undefined}
        status="responded"
        response={{ action, content: { allow_directories: consent } }}
      />,
    );
    expect(screen.getByText(label)).toBeDefined();
    expect(screen.queryByRole("button")).toBeNull();
    if (action === "accept" && consent && hasScope) {
      for (const directory of props.permissionDirectories) {
        expect(screen.getByText(directory, { selector: "code" })).toBeDefined();
      }
    }
  });
});

describe("ApprovalCard — accept & allow all edits", () => {
  beforeEach(() => {
    useChatStore.setState({ conversationId: "conv_abc", blocks: [] });
  });

  it("renders the third button only when allowAllEdits is set", () => {
    // The button must appear exactly when the server stamped the
    // edit-tool hint. If it leaked onto every binary card, users on
    // non-edit / non-claude-native prompts would see an action that
    // can't switch acceptEdits mode (a no-op).
    const { rerender } = render(
      <ApprovalCard
        elicitationId="elic_edit"
        message="Claude wants to call **Edit**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Edit({})"
        requestedSchema={{}}
        status="pending"
        response={null}
        allowAllEdits={true}
      />,
    );
    expect(screen.getByRole("button", { name: /accept & allow all edits/i })).toBeDefined();
    // Approve and Reject still flank it.
    expect(screen.getByRole("button", { name: /^approve$/i })).toBeDefined();
    expect(screen.getByRole("button", { name: /reject/i })).toBeDefined();

    // Without the hint (the default for Bash, codex, claude-sdk, etc.)
    // the third button is gone — proving the gating, not just that the
    // button can render.
    rerender(
      <ApprovalCard
        elicitationId="elic_bash"
        message="Claude wants to call **Bash**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Bash({})"
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    expect(screen.queryByRole("button", { name: /accept & allow all edits/i })).toBeNull();
  });

  it("submits {action: 'accept', content: {allow_all_edits: true}} on click", () => {
    // The server reads ``content.allow_all_edits`` to emit the
    // ``setMode`` permission update. A wrong content shape here means
    // the session never switches to acceptEdits and the button
    // silently degrades to a plain Approve.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_edit_click"
        message="Claude wants to call **Write**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Write({})"
        requestedSchema={{}}
        status="pending"
        response={null}
        allowAllEdits={true}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /accept & allow all edits/i }));

    expect(submitSpy).toHaveBeenCalledWith("elic_edit_click", "accept", {
      allow_all_edits: true,
    });
  });

  it("renders the auto-accepting-edits label in the responded state", () => {
    // After accepting via the button, the store stamps
    // ``content.allow_all_edits`` so the responded pill reflects that
    // the session switched to auto-accept-edits — distinct from a
    // plain "Approved".
    render(
      <ApprovalCard
        elicitationId="elic_edit_done"
        message="Claude wants to call **Edit**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Edit({})"
        requestedSchema={{}}
        status="responded"
        response={{ action: "accept", content: { allow_all_edits: true } }}
        allowAllEdits={true}
      />,
    );

    expect(screen.getByText(/auto-accepting edits/i)).toBeDefined();
  });
});

describe("ApprovalCard — approve & don't ask again (persistent allow rule)", () => {
  beforeEach(() => {
    useChatStore.setState({ conversationId: "conv_abc", blocks: [] });
  });

  it("labels the remember button by the WebFetch host and hides it without the hint", () => {
    // The server stamps ``remember_scope`` only for non-edit tools.
    // For WebFetch the button names the domain so the user knows the
    // rule is domain-scoped, not tool-wide.
    const { rerender } = render(
      <ApprovalCard
        elicitationId="elic_wf"
        message="Claude wants to call **WebFetch**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview='WebFetch({"url": "https://github.com/a/b"})'
        requestedSchema={{}}
        status="pending"
        response={null}
        rememberScope={{ tool: "WebFetch", host: "github.com" }}
      />,
    );
    const rememberButton = screen.getByRole("button", {
      name: /don't ask again for github\.com/i,
    });
    expect(rememberButton).toBeDefined();
    // The tooltip spells out the (session-scoped) domain grant.
    expect(rememberButton.getAttribute("title")).toBe(
      "Won't ask again for github.com for the rest of this session",
    );
    expect(screen.getByRole("button", { name: /^approve$/i })).toBeDefined();
    expect(screen.getByRole("button", { name: /reject/i })).toBeDefined();

    // No hint (edit tool / ExitPlanMode / AskUserQuestion) → no button.
    rerender(
      <ApprovalCard
        elicitationId="elic_edit"
        message="Claude wants to call **Edit**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Edit({})"
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );
    expect(screen.queryByTestId("approval-card-remember")).toBeNull();
  });

  it("labels the remember button by the tool name for a tool-wide scope", () => {
    // Non-WebFetch tools get a tool-wide scope (no host), so the
    // button names the tool instead of a domain.
    render(
      <ApprovalCard
        elicitationId="elic_bash"
        message="Claude wants to call **Bash**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Bash({})"
        requestedSchema={{}}
        status="pending"
        response={null}
        rememberScope={{ tool: "Bash" }}
      />,
    );
    const rememberButton = screen.getByRole("button", { name: /don't ask again for Bash/i });
    expect(rememberButton).toBeDefined();
    // Tool-wide grant is broader than a domain — the tooltip says "any".
    expect(rememberButton.getAttribute("title")).toBe(
      "Won't ask again for any Bash call for the rest of this session",
    );
  });

  it("submits {action: 'accept', content: {remember: true}} on click", () => {
    // The server reads ``content.remember`` to emit the ``addRules``
    // permission update; it re-derives the scope itself, so the client
    // sends only the flag.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_wf_click"
        message="Claude wants to call **WebFetch**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview='WebFetch({"url": "https://github.com/a/b"})'
        requestedSchema={{}}
        status="pending"
        response={null}
        rememberScope={{ tool: "WebFetch", host: "github.com" }}
      />,
    );

    fireEvent.click(screen.getByTestId("approval-card-remember"));

    expect(submitSpy).toHaveBeenCalledWith("elic_wf_click", "accept", {
      remember: true,
    });
  });

  it("renders the won't-ask-again label in the responded state", () => {
    render(
      <ApprovalCard
        elicitationId="elic_wf_done"
        message="Claude wants to call **WebFetch**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview='WebFetch({"url": "https://github.com/a/b"})'
        requestedSchema={{}}
        status="responded"
        response={{ action: "accept", content: { remember: true } }}
        rememberScope={{ tool: "WebFetch", host: "github.com" }}
      />,
    );

    expect(screen.getByText(/won't ask again for github\.com/i)).toBeDefined();
  });
});

describe("ApprovalCard — Codex MCP persistence choices", () => {
  it("renders advertised persistence modes and returns the selected mode in _meta", () => {
    const submitSpy = vi.fn();
    render(
      <ApprovalCard
        elicitationId="elic_codex_mcp"
        message={'Allow the omnigent MCP server to run tool "sys_read_inbox"?'}
        phase="codex_mcp_elicitation"
        policyName="codex_native_mcp_elicitation"
        contentPreview="{}"
        requestedSchema={{}}
        status="pending"
        response={null}
        codexPersistModes={["session", "always"]}
        onSubmit={submitSpy}
      />,
    );

    const sessionButton = screen.getByRole("button", { name: /approve for this session/i });
    const alwaysButton = screen.getByRole("button", { name: /always allow/i });
    expect(sessionButton).toBeDefined();
    expect(alwaysButton).toBeDefined();

    fireEvent.click(sessionButton);
    expect(submitSpy).toHaveBeenCalledWith("elic_codex_mcp", "accept", undefined, {
      persist: "session",
    });

    fireEvent.click(alwaysButton);
    expect(submitSpy).toHaveBeenLastCalledWith("elic_codex_mcp", "accept", undefined, {
      persist: "always",
    });
  });
});

describe("ApprovalCard — Claude MCP URL consent", () => {
  it.each(
    [
      ["Allow link", "accept"],
      ["Decline", "decline"],
      ["Cancel", "cancel"],
    ].flatMap(([label, action]) =>
      ["claude_native_mcp_elicitation", "claude_sdk_mcp_elicitation"].map((policyName) => [
        label,
        action,
        policyName,
      ]),
    ),
  )("sends %s as %s without opening the URL for %s", (label, action, policyName) => {
    const submit = vi.fn();
    render(
      <ApprovalCard
        elicitationId="elic_url"
        message="Authorize the fixture"
        phase="mcp_elicitation"
        policyName={policyName}
        contentPreview=""
        requestedSchema={{}}
        url="https://example.com/authorize"
        status="pending"
        response={null}
        onSubmit={submit}
      />,
    );
    const link = screen.getByRole("link", { name: /open approval page/i });
    expect(link).toHaveAttribute("href", "https://example.com/authorize");
    fireEvent.click(screen.getByRole("button", { name: label }));
    expect(submit).toHaveBeenCalledWith("elic_url", action);
  });

  it("does not alter other external URL cards", () => {
    render(
      <ApprovalCard
        elicitationId="elic_other"
        message="Authorize"
        phase="mcp_elicitation"
        policyName="other"
        contentPreview=""
        requestedSchema={{}}
        url="https://example.com/authorize"
        status="pending"
        response={null}
      />,
    );
    expect(screen.getByRole("link", { name: /open approval page/i })).toBeDefined();
    expect(screen.queryByRole("button", { name: "Allow link" })).toBeNull();
  });
});

describe("ApprovalCard — MCP multi-select", () => {
  it.each([
    [{ type: "string", enum: ["basic", "pro"] }, [], {}],
    [{ type: "string", enum: ["basic", "pro"], default: "pro" }, ["answer"], { answer: "pro" }],
  ])("preserves optional and default single-choice answers", (answer, required, expected) => {
    const submit = vi.fn();
    render(
      <ApprovalCard
        elicitationId="elic_single"
        message="Choose"
        phase="mcp_elicitation"
        policyName="claude_native_mcp_elicitation"
        contentPreview=""
        requestedSchema={{ type: "object", properties: { answer }, required }}
        status="pending"
        response={null}
        onSubmit={submit}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Submit" }));
    expect(submit).toHaveBeenCalledWith("elic_single", "accept", expected);
  });

  it("lets an optional choice be cleared without sending it", () => {
    const submit = vi.fn();
    render(
      <ApprovalCard
        elicitationId="elic_optional"
        message="Choose"
        phase="mcp_elicitation"
        policyName="claude_native_mcp_elicitation"
        contentPreview=""
        requestedSchema={{
          type: "object",
          properties: {
            note: { type: "string", default: "ready" },
            tier: { type: "string", enum: ["basic", "pro"] },
          },
        }}
        status="pending"
        response={null}
        onSubmit={submit}
      />,
    );
    const tier = screen.getByRole("combobox", { name: "tier" });
    fireEvent.change(tier, { target: { value: "value:pro" } });
    fireEvent.change(tier, { target: { value: "" } });
    const button = screen.getByRole("button", { name: "Submit" });
    expect(button).not.toBeDisabled();
    fireEvent.click(button);
    expect(submit).toHaveBeenCalledWith("elic_optional", "accept", { note: "ready" });
  });

  it.each([
    {
      type: "string",
      oneOf: [
        { const: "", title: "Empty" },
        { const: "a", title: "A" },
      ],
      default: "",
    },
    { type: "string", enum: ["", "a"], default: "" },
  ])("distinguishes the empty string choice from the placeholder", (answer) => {
    const submit = vi.fn();
    render(
      <ApprovalCard
        elicitationId="elic_empty"
        message="Choose"
        phase="mcp_elicitation"
        policyName="claude_native_mcp_elicitation"
        contentPreview=""
        requestedSchema={{ type: "object", properties: { answer }, required: ["answer"] }}
        status="pending"
        response={null}
        onSubmit={submit}
      />,
    );
    expect(screen.getByRole("combobox", { name: /answer/i })).toHaveValue("value:");
    fireEvent.click(screen.getByRole("button", { name: "Submit" }));
    expect(submit).toHaveBeenCalledWith("elic_empty", "accept", { answer: "" });
  });

  it("submits the selected values as an array", () => {
    const submit = vi.fn();
    render(
      <ApprovalCard
        elicitationId="elic_multi"
        message="Choose channels"
        phase="mcp_elicitation"
        policyName="claude_native_mcp_elicitation"
        contentPreview=""
        requestedSchema={{
          type: "object",
          properties: {
            channels: {
              type: "array",
              items: { type: "string", enum: ["alpha", "beta", "gamma"] },
              minItems: 1,
            },
          },
          required: ["channels"],
        }}
        status="pending"
        response={null}
        onSubmit={submit}
      />,
    );
    const button = screen.getByRole("button", { name: "Submit" });
    expect(button).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: "alpha" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "gamma" }));
    fireEvent.click(button);
    expect(submit).toHaveBeenCalledWith("elic_multi", "accept", { channels: ["alpha", "gamma"] });
  });

  it("sends a declared empty-string default and false / zero defaults", () => {
    const submit = vi.fn();
    render(
      <ApprovalCard
        elicitationId="elic_defaults"
        message="Confirm values"
        phase="mcp_elicitation"
        policyName="claude_native_mcp_elicitation"
        contentPreview=""
        requestedSchema={{
          type: "object",
          properties: {
            note: { type: "string", default: "" },
            count: { type: "integer", default: 0 },
            notify: { type: "boolean", default: false },
          },
          required: ["note", "count", "notify"],
        }}
        status="pending"
        response={null}
        onSubmit={submit}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Submit" }));
    expect(submit).toHaveBeenCalledWith("elic_defaults", "accept", {
      note: "",
      count: 0,
      notify: false,
    });
  });

  it("shows titled MCP options and sends their constants", () => {
    const submit = vi.fn();
    render(
      <ApprovalCard
        elicitationId="elic_titled"
        message="Choose"
        phase="mcp_elicitation"
        policyName="claude_native_mcp_elicitation"
        contentPreview=""
        requestedSchema={{
          type: "object",
          properties: {
            tier: {
              type: "string",
              oneOf: [
                { const: "basic", title: "Basic" },
                { const: "pro", title: "Professional" },
              ],
            },
            channels: {
              type: "array",
              items: {
                anyOf: [
                  { const: "a", title: "Alpha" },
                  { const: "b", title: "Beta" },
                ],
              },
            },
          },
          required: ["tier", "channels"],
        }}
        status="pending"
        response={null}
        onSubmit={submit}
      />,
    );
    fireEvent.change(screen.getByRole("combobox", { name: /tier/i }), {
      target: { value: "value:pro" },
    });
    fireEvent.click(screen.getByRole("checkbox", { name: "Beta" }));
    fireEvent.click(screen.getByRole("button", { name: "Submit" }));
    expect(submit).toHaveBeenCalledWith("elic_titled", "accept", { tier: "pro", channels: ["b"] });
  });

  it("shows legacy enum labels when answer is the only field", () => {
    render(
      <ApprovalCard
        elicitationId="elic_legacy"
        message="Choose"
        phase="mcp_elicitation"
        policyName="claude_native_mcp_elicitation"
        contentPreview=""
        requestedSchema={{
          type: "object",
          properties: { answer: { type: "string", enum: ["b"], enumNames: ["Beta"] } },
        }}
        status="pending"
        response={null}
      />,
    );
    expect(screen.getByRole("option", { name: "Beta" })).toHaveValue("value:b");
  });
});

describe("ApprovalCard — Antigravity permission prompt details", () => {
  const baseProps = {
    elicitationId: "elic_agy_perm",
    message: "Antigravity wants to run: pwd",
    phase: "agy_permission",
    policyName: "agy_native_permission",
    contentPreview: "",
    requestedSchema: {},
  } as const;

  it("shows the action description and both persist choices when advertised", () => {
    const submitSpy = vi.fn();
    render(
      <ApprovalCard
        {...baseProps}
        status="pending"
        response={null}
        agyPermission={{ actionDescription: "Running pwd command", alwaysAllowPattern: "pwd" }}
        onSubmit={submitSpy}
      />,
    );

    expect(screen.getByText("Running pwd command")).toBeDefined();
    const sessionAllow = screen.getByRole("button", {
      name: "Allow commands starting with pwd for this session",
    });
    expect(sessionAllow.getAttribute("title")).toBe(
      "Ask Antigravity to allow commands starting with “pwd” for this conversation",
    );
    fireEvent.click(sessionAllow);
    expect(submitSpy).toHaveBeenCalledWith("elic_agy_perm", "accept", undefined, {
      persist: "session",
    });
    const alwaysAllow = screen.getByRole("button", {
      name: "Always allow commands starting with pwd",
    });
    expect(alwaysAllow.getAttribute("title")).toBe(
      "Ask Antigravity to save a rule allowing commands starting with “pwd” for this Omnigent session",
    );
    fireEvent.click(alwaysAllow);
    expect(submitSpy).toHaveBeenCalledWith("elic_agy_perm", "accept", undefined, {
      persist: "always",
    });
  });

  it("keeps long persist patterns on one line without hiding the session scope", () => {
    const pattern = "python3 -c 'import sys; print(sys.version)' && ".repeat(6).trim();
    render(
      <ApprovalCard
        {...baseProps}
        status="pending"
        response={null}
        agyPermission={{ actionDescription: "Running a script", alwaysAllowPattern: pattern }}
        onSubmit={vi.fn()}
      />,
    );

    const sessionAllow = screen.getByRole("button", {
      name: `Allow commands starting with ${pattern} for this session`,
    });
    const alwaysAllow = screen.getByRole("button", {
      name: `Always allow commands starting with ${pattern}`,
    });
    for (const button of [sessionAllow, alwaysAllow]) {
      expectOneLinePrefixButton(button, pattern);
    }
    // The scope suffix is a separate item that does not shrink ahead of the pattern.
    const scope = within(sessionAllow).getByText("for this session");
    expect(scope).not.toHaveClass("shrink-[1000]");
    expect(scope).toHaveClass("mobile-app:whitespace-normal");
  });

  it("offers no persist choice when agy's prompt advertises none", () => {
    render(
      <ApprovalCard
        {...baseProps}
        status="pending"
        response={null}
        agyPermission={{ actionDescription: "Running pwd command", alwaysAllowPattern: null }}
        onSubmit={vi.fn()}
      />,
    );

    expect(screen.queryByTestId("approval-card-agy-session-allow")).toBeNull();
    expect(screen.queryByTestId("approval-card-agy-always-allow")).toBeNull();
    expect(screen.getByRole("button", { name: /^approve$/i })).toBeDefined();
  });

  it("records an always-allow request without claiming it was saved", () => {
    render(
      <ApprovalCard
        {...baseProps}
        status="responded"
        response={{ action: "accept", _meta: { persist: "always" } }}
        agyPermission={{ actionDescription: "Running pwd command", alwaysAllowPattern: "pwd" }}
      />,
    );

    expect(screen.getByText("Always allow requested")).toBeDefined();
  });

  it("records a session allow request without claiming it was saved", () => {
    render(
      <ApprovalCard
        {...baseProps}
        status="responded"
        response={{ action: "accept", _meta: { persist: "session" } }}
        agyPermission={{ actionDescription: "Running pwd command", alwaysAllowPattern: "pwd" }}
      />,
    );

    expect(screen.getByText("Session allow requested")).toBeDefined();
  });
});

describe("ApprovalCard — multi-choice options", () => {
  beforeEach(() => {
    useChatStore.setState({
      conversationId: "conv_abc",
      blocks: [],
    });
  });

  it("renders one button per option when requestedSchema describes an enum answer", () => {
    // The ask-user-question endpoint produces a schema with an
    // enum on `properties.answer`. The card must render those as
    // option buttons — without this branch the user sees an
    // approve/reject pair that doesn't match the question Claude
    // asked.
    render(
      <ApprovalCard
        elicitationId="elic_aqu"
        message="Which framework should we use?"
        phase="ask_user_question"
        policyName="claude_native_ask_user_question"
        contentPreview="Which framework should we use?"
        requestedSchema={{
          type: "object",
          properties: {
            answer: { type: "string", enum: ["React", "Vue", "Svelte"] },
          },
          required: ["answer"],
        }}
        status="pending"
        response={null}
      />,
    );

    const container = screen.getByTestId("approval-card-options");
    expect(container).toBeDefined();
    expect(screen.getByRole("button", { name: "React" })).toBeDefined();
    expect(screen.getByRole("button", { name: "Vue" })).toBeDefined();
    expect(screen.getByRole("button", { name: "Svelte" })).toBeDefined();
    // The preview only repeats the question.
    expect(screen.queryByText("Which framework should we use?", { selector: "pre" })).toBeNull();
    // No binary buttons in this mode.
    expect(screen.queryByRole("button", { name: /approve/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /reject/i })).toBeNull();
  });

  it("shows the call that the options are about", () => {
    // An ACP agent's own scopes arrive as options, and only the preview says what would run.
    render(
      <ApprovalCard
        elicitationId="elic_acp"
        message="Devin wants to use **Ran command**"
        phase="tool_call"
        policyName="devin_sdk_permission"
        contentPreview={'Ran command({"command": "rm -rf ./orders"})'}
        requestedSchema={{
          type: "object",
          properties: {
            answer: { type: "string", enum: ["Allow", "Allow this session", "Reject"] },
          },
          required: ["answer"],
        }}
        status="pending"
        response={null}
      />,
    );

    expect(screen.getByText(/rm -rf \.\/orders/, { selector: "pre" })).toBeDefined();
    expect(screen.getByRole("button", { name: "Allow this session" })).toBeDefined();
  });

  it("submits {action: 'accept', content: {answer: <label>}} when an option is clicked", () => {
    // The hook endpoint shapes `updatedInput.answers` from the
    // content payload — if the click submits an empty or wrong
    // content shape, the endpoint falls through to TUI and the
    // selection is lost.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_pick"
        message="Pick one"
        phase="ask_user_question"
        policyName="claude_native_ask_user_question"
        contentPreview="Pick one"
        requestedSchema={{
          type: "object",
          properties: {
            answer: { type: "string", enum: ["Alpha", "Beta"] },
          },
        }}
        status="pending"
        response={null}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Beta" }));

    expect(submitSpy).toHaveBeenCalledWith("elic_pick", "accept", { answer: "Beta" });
  });

  it("renders 'Selected: <label>' on the responded card when content carries an answer", () => {
    // The store stamps `response.content.answer` after a successful
    // submit so the responded pill can show the actual choice
    // rather than a generic "Approved" label.
    render(
      <ApprovalCard
        elicitationId="elic_done"
        message="Pick one"
        phase="ask_user_question"
        policyName="claude_native_ask_user_question"
        contentPreview="Pick one"
        requestedSchema={{
          type: "object",
          properties: {
            answer: { type: "string", enum: ["Alpha", "Beta"] },
          },
        }}
        status="responded"
        response={{ action: "accept", content: { answer: "Alpha" } }}
      />,
    );

    expect(screen.getByText(/Selected: Alpha/)).toBeDefined();
  });
});

describe("ApprovalCard — AskUserQuestion form (parsed from content_preview)", () => {
  beforeEach(() => {
    useChatStore.setState({ conversationId: "conv_abc", blocks: [] });
  });

  const sampleSinglePreview =
    'AskUserQuestion({"questions": [{"question": "Which framework?", ' +
    '"header": "Framework", "options": [{"label": "React"}, {"label": "Vue"}], ' +
    '"multiSelect": false}]})';

  const sampleMultiPreview =
    'AskUserQuestion({"questions": [' +
    '{"question": "Pick snacks", "options": ' +
    '[{"label": "Popcorn"}, {"label": "Pretzels"}], "multiSelect": true}]})';

  it("renders the form (radio inputs) for a single-select question", () => {
    // Single-select must use radios so the user can only pick one
    // — checkboxes would imply multi-select which mismatches the
    // tool's contract. Includes the trailing custom-input row's
    // radio for free-form entry.
    render(
      <ApprovalCard
        elicitationId="elic_form"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    expect(screen.getByTestId("ask-user-question-form")).toBeDefined();
    expect(screen.getByText("Which framework?")).toBeDefined();
    expect(screen.getByText("Framework")).toBeDefined();
    // 2 option radios + 1 custom-row radio (free-form).
    const radios = screen.getAllByRole("radio");
    expect(radios).toHaveLength(3);
    expect(radios[0]!.getAttribute("type")).toBe("radio");
  });

  it("renders checkbox inputs for a multiSelect question", () => {
    render(
      <ApprovalCard
        elicitationId="elic_multi"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleMultiPreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    // 2 option checkboxes + 1 custom-row checkbox (free-form).
    const checkboxes = screen.getAllByRole("checkbox");
    expect(checkboxes).toHaveLength(3);
    expect(checkboxes[0]!.getAttribute("type")).toBe("checkbox");
  });

  it("gates Submit until a multi-select question has at least one selection", () => {
    // Without this gate Submit fires with half-filled answers and
    // the user can't tell which questions still need attention.
    render(
      <ApprovalCard
        elicitationId="elic_gate"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleMultiPreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    const submit = screen.getByRole("button", { name: /submit/i });
    expect(submit.hasAttribute("disabled")).toBe(true);

    fireEvent.click(screen.getByLabelText("Popcorn"));
    expect(submit.hasAttribute("disabled")).toBe(false);
    fireEvent.click(screen.getByLabelText("Popcorn"));
    expect(submit.hasAttribute("disabled")).toBe(true);
  });

  it.each(["React", "Vue"])("submits the chosen answer %s only on Submit", (answer) => {
    // The chat store gets ``{action: "accept", content}`` where
    // ``content`` IS the flat answers map — each question text is
    // a top-level key, with the selected label as the value.
    // Matches MCP's ElicitResult.content shape (str|int|float|bool|
    // list[str]|null per field). Wrapping in a nested ``answers``
    // object would fail server-side validation.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId={`elic_submit_${answer}`}
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    expect(screen.getByLabelText("React")).toBeChecked();
    expect(screen.getByLabelText("Vue")).not.toBeChecked();
    expect(submitSpy).not.toHaveBeenCalled();
    if (answer === "Vue") fireEvent.click(screen.getByLabelText("Vue"));
    fireEvent.click(screen.getByRole("button", { name: /submit/i }));

    expect(submitSpy).toHaveBeenCalledWith(`elic_submit_${answer}`, "accept", {
      "Which framework?": answer,
    });
  });

  it("submits structured question answers keyed by id when present", () => {
    // Codex requestUserInput questions carry stable ids that the
    // app-server expects in the result. The display text is only UI
    // copy; submitting by text would make the server return an empty
    // answers object to Codex.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_codex_id"
        message="Codex needs input"
        phase="codex_request_user_input"
        policyName="codex_native_request_user_input"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              id: "framework",
              question: "Which framework?",
              header: "Framework",
              options: [{ label: "React" }, { label: "Vue" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    fireEvent.click(screen.getByLabelText("React"));
    fireEvent.click(screen.getByRole("button", { name: /submit/i }));

    expect(submitSpy).toHaveBeenCalledWith("elic_codex_id", "accept", {
      framework: "React",
    });
  });

  it("titles a Genie question as Genie even though its phase is the Codex one", () => {
    render(
      <ApprovalCard
        elicitationId="elic_genie_question"
        message="Genie needs input"
        phase="codex_request_user_input"
        policyName="genie_native_request_user_input"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              id: "framework",
              question: "Which framework?",
              header: "Framework",
              options: [{ label: "React" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.getByText("Genie needs input")).toBeDefined();
    expect(screen.queryByText("Codex needs input")).toBeNull();
  });

  it("labels Codex structured input prompts as Codex prompts", () => {
    // Codex and Claude share the structured AskUserQuestion renderer,
    // but the title must reflect the producer. Otherwise a Codex plan
    // prompt in web incorrectly says "Claude has questions".
    render(
      <ApprovalCard
        elicitationId="elic_codex_label"
        message="Codex needs input"
        phase="codex_request_user_input"
        policyName="codex_native_request_user_input"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              id: "plan_decision",
              question: "Implement this plan?",
              header: "Plan",
              options: [{ label: "Yes, implement this plan" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.getByText("Codex needs input")).toBeDefined();
    expect(screen.queryByText("Claude has questions")).toBeNull();
  });

  it("titles a workflow question with the task waiting on it, on any harness", () => {
    render(
      <ApprovalCard
        elicitationId="elicit_journal_1"
        message="Waiting for you on Review and approve the plan"
        phase="workflow_request_input"
        policyName=""
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              question: "Approve this plan?",
              header: "Plan approval",
              options: [{ label: "Approve (recommended)" }, { label: "Request changes" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.getByText("Waiting for you on Review and approve the plan")).toBeDefined();
    expect(screen.queryByText("Claude has questions")).toBeNull();
  });

  it("labels Antigravity structured input prompts as Antigravity prompts", () => {
    // Antigravity (agy) reuses the same AskUserQuestion renderer via the
    // ``ask_user_question`` extra, so the title must reflect the producer
    // rather than defaulting to "Claude has questions".
    render(
      <ApprovalCard
        elicitationId="elic_agy_label"
        message="Antigravity needs your input"
        phase="agy_ask_question"
        policyName="agy_native_ask_question"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              id: "0",
              question: "What type of project?",
              options: [{ label: "Web app" }, { label: "CLI tool" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.getByText("Antigravity needs your input")).toBeDefined();
    expect(screen.queryByText("Claude has questions")).toBeNull();
  });

  it.each([
    {
      name: "Cursor policy",
      policyName: "cursor_native_permission",
      phase: "pre_tool_use",
      title: "Cursor has questions",
    },
    {
      name: "Devin policy",
      policyName: "devin_native_ask_question",
      phase: "pre_tool_use",
      title: "Devin needs your input",
    },
    {
      name: "Devin phase without a policy",
      policyName: "",
      phase: "devin_ask_question",
      title: "Devin needs your input",
    },
    {
      name: "Antigravity phase ahead of Cursor policy",
      policyName: "cursor_native_permission",
      phase: "agy_ask_question",
      title: "Antigravity needs your input",
    },
    {
      name: "the legacy default for unknown prefixes",
      policyName: "question_policy",
      phase: "pre_tool_use",
      title: "Claude has questions",
    },
  ])("labels structured input prompts using $name", ({ policyName, phase, title }) => {
    render(
      <ApprovalCard
        elicitationId="elic_question_label"
        message="AskQuestion Demo"
        phase={phase}
        policyName={policyName}
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              id: "demo_topic",
              question: "What kind of example would you like to see?",
              options: [{ label: "A coding-related question" }, { label: "A workflow question" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.getByText(title)).toBeDefined();
  });

  it.each([
    {
      name: "select",
      harness: "Pi",
      options: [{ label: "Allow" }, { label: "Block" }],
      isOther: false,
      value: "Allow",
      textInput: undefined,
    },
    {
      name: "input",
      harness: "Pi",
      options: [],
      isOther: true,
      value: "hello world",
      textInput: undefined,
    },
    ...["original note", "Keep as-is", "", "  two\nlines\n"].map((value) => ({
      name: `editor ${JSON.stringify(value)}`,
      harness: "Pi",
      options: [],
      isOther: true,
      value,
      textInput: { default: "original note" },
    })),
    {
      name: "plan choice",
      harness: "Codex",
      options: [{ label: "Implement the plan" }, { label: "Keep planning" }],
      isOther: false,
      value: "Implement the plan",
      textInput: undefined,
    },
  ])(
    "submits a $harness $name using its supported inputs",
    ({ name, options, isOther, value, harness, textInput }) => {
      // A spied submit keeps the draft, so each case gets its own card.
      const elicitationId = `elic_pi_${name}`;
      const submitSpy = vi.fn().mockResolvedValue(undefined);
      useChatStore.setState({ submitApproval: submitSpy } as Partial<
        ReturnType<typeof useChatStore.getState>
      >);
      render(
        <ApprovalCard
          elicitationId={elicitationId}
          message="Pi question"
          phase={harness === "Pi" ? "pi_extension_ui" : "codex_request_user_input"}
          policyName={
            harness === "Pi" ? "pi_native_extension_ui" : "codex_native_request_user_input"
          }
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          askUserQuestion={{
            questions: [
              {
                id: "0",
                question: "Pi question",
                options,
                multiSelect: false,
                isOther,
                textInput,
              },
            ],
          }}
        />,
      );
      expect(
        screen.getByText(harness === "Pi" ? "Pi needs your input" : "Codex needs input"),
      ).toBeDefined();
      expect(screen.queryByText("Claude has questions")).toBeNull();
      const submit = screen.getByTestId("ask-user-question-submit");
      expect(submit.hasAttribute("disabled")).toBe(!textInput && options.length === 0);
      if (textInput) {
        expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue(textInput.default);
      }
      if (isOther) {
        if (value !== textInput?.default) {
          fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
            target: { value },
          });
        }
      } else {
        expect(screen.queryByTestId("ask-user-question-custom-input")).toBeNull();
        expect(screen.getByLabelText(value)).toBeChecked();
      }
      expect(submit.hasAttribute("disabled")).toBe(false);
      fireEvent.click(submit);
      expect(submitSpy).toHaveBeenCalledWith(elicitationId, "accept", { "0": value });
    },
  );

  it("submits multi-select answers as an array", () => {
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_multi_submit"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleMultiPreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    fireEvent.click(screen.getByLabelText("Popcorn"));
    fireEvent.click(screen.getByLabelText("Pretzels"));
    fireEvent.click(screen.getByRole("button", { name: /submit/i }));

    expect(submitSpy).toHaveBeenCalledWith("elic_multi_submit", "accept", {
      "Pick snacks": ["Popcorn", "Pretzels"],
    });
  });

  it("prefers the server-stamped askUserQuestion payload over content_preview", () => {
    // The structured payload carries the FULL questions+options
    // (not subject to content_preview's 1024-char truncation). The
    // card MUST render the structured version when both are
    // present, even if content_preview is empty or wrong.
    render(
      <ApprovalCard
        elicitationId="elic_structured"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="AskUserQuestion(<TRUNCATED-GARBAGE>"
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              question: "Which database?",
              options: [{ label: "Postgres" }, { label: "MySQL" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.getByTestId("ask-user-question-form")).toBeDefined();
    expect(screen.getByText("Which database?")).toBeDefined();
    expect(screen.getByLabelText("Postgres")).toBeDefined();
    expect(screen.getByLabelText("MySQL")).toBeDefined();
  });

  it("renders one question at a time and navigates between them via Prev/Next", () => {
    // Carousel layout: only the current question's fieldset is in
    // the DOM. Without this guard the form stacks every question
    // vertically, which becomes unreadable for 3+ question batches.
    render(
      <ApprovalCard
        elicitationId="elic_carousel"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              question: "First?",
              header: "",
              options: [{ label: "A", description: "" }],
              multiSelect: false,
            },
            {
              question: "Second?",
              header: "",
              options: [{ label: "B", description: "" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    // Only the first question's fieldset is rendered.
    expect(screen.getByTestId("ask-user-question-progress").textContent).toBe("Question 1 of 2:");
    expect(screen.getByText("First?")).toBeDefined();
    expect(screen.queryByText("Second?")).toBeNull();

    // Next reveals the second question.
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    expect(screen.getByTestId("ask-user-question-progress").textContent).toBe("Question 2 of 2:");
    expect(screen.queryByText("First?")).toBeNull();
    expect(screen.getByText("Second?")).toBeDefined();

    // Prev returns to the first.
    fireEvent.click(screen.getByTestId("ask-user-question-prev"));
    expect(screen.getByText("First?")).toBeDefined();
  });

  it("submits every default after navigating to the final question", () => {
    // Submit is the only path to commit the form, so it only
    // makes sense on the last slide — earlier slides expose Next.
    // Without this, users could submit prematurely and the LLM
    // sees half-filled answers.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);
    render(
      <ApprovalCard
        elicitationId="elic_submit_last"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{
          questions: [
            {
              question: "Q1",
              header: "",
              options: [{ label: "A", description: "" }],
              multiSelect: false,
            },
            {
              question: "Q2",
              header: "",
              options: [{ label: "B", description: "" }],
              multiSelect: false,
            },
          ],
        }}
      />,
    );

    expect(screen.queryByTestId("ask-user-question-submit")).toBeNull();
    expect(screen.getByLabelText("A")).toBeChecked();
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    expect(screen.getByLabelText("B")).toBeChecked();
    expect(submitSpy).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    expect(submitSpy).toHaveBeenCalledWith("elic_submit_last", "accept", { Q1: "A", Q2: "B" });
  });

  it("accepts a custom-text answer that wins over the radio selection", () => {
    // Single-select: typing in the custom input OVERRIDES any
    // selected radio. The user clearly wants their typed value;
    // submitting a stale radio click would silently lose the
    // free-form answer.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_custom_single"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    fireEvent.click(screen.getByLabelText("React"));
    fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
      target: { value: "Solid" },
    });
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));

    expect(submitSpy).toHaveBeenCalledWith("elic_custom_single", "accept", {
      "Which framework?": "Solid",
    });
  });

  it("appends custom-text answer to multi-select checkbox selections", () => {
    // Multi-select: custom text is APPENDED to the checked
    // options on submit. The user can both pick known options
    // AND volunteer a free-form addition.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);

    render(
      <ApprovalCard
        elicitationId="elic_custom_multi"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleMultiPreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    fireEvent.click(screen.getByLabelText("Popcorn"));
    fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
      target: { value: "Chips" },
    });
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));

    expect(submitSpy).toHaveBeenCalledWith("elic_custom_multi", "accept", {
      "Pick snacks": ["Popcorn", "Chips"],
    });
  });

  it("auto-checks the custom radio when the user starts typing", () => {
    // The custom row's radio/checkbox needs to be selected for
    // the typed value to count as the answer. Auto-checking on
    // first keystroke means the user doesn't have to click twice
    // (type + click radio). Without this, typing alone leaves the
    // question "unanswered" which surprises the user — they typed
    // something, yet Submit stays disabled.
    render(
      <ApprovalCard
        elicitationId="elic_autocheck"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="pending"
        response={null}
      />,
    );

    const customToggle = screen.getByTestId("ask-user-question-custom-toggle") as HTMLInputElement;
    expect(customToggle.checked).toBe(false);

    fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
      target: { value: "Solid" },
    });

    // Picking up the latest DOM state — auto-check should now be on.
    expect(
      (screen.getByTestId("ask-user-question-custom-toggle") as HTMLInputElement).checked,
    ).toBe(true);
    expect(screen.getByTestId("ask-user-question-submit").hasAttribute("disabled")).toBe(false);
  });

  const twoPane = {
    label: "Two-pane",
    description: "Side-by-side",
    preview: "[editor] | [output]",
  };
  const single = { label: "Single", description: "One pane", preview: "[editor only]" };
  const keepCurrent = { label: "Keep current", description: "No change" };

  function renderLayoutQuestion(options: ClaudeQuestionOption[], multiSelect = false) {
    render(
      <ApprovalCard
        elicitationId="elic_preview"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        askUserQuestion={{ questions: [{ question: "Layout?", header: "", options, multiSelect }] }}
      />,
    );
  }

  const previewText = () => screen.queryByTestId("ask-user-question-previews")?.textContent ?? null;

  it("preselects the first option and previews it, then follows the selection", () => {
    renderLayoutQuestion([twoPane, single, keepCurrent]);

    expect(previewText()).toContain("[editor] | [output]");
    expect(previewText()).not.toContain("[editor only]");
    expect(screen.getByLabelText(/Two-pane/)).toBeChecked();
    expect(screen.getAllByRole("radio", { checked: true })).toHaveLength(1);
    expect(screen.getByTestId("ask-user-question-submit")).toBeEnabled();

    // Description is concatenated into the label text by the DOM
    // so a literal ``getByLabelText("Single")`` doesn't match;
    // a regex picks out the label by its prefix.
    fireEvent.click(screen.getByLabelText(/Single/));
    expect(previewText()).toContain("[editor only]");
    expect(previewText()).not.toContain("[editor] | [output]");

    fireEvent.click(screen.getByLabelText(/Keep current/));
    expect(previewText()).toBeNull();

    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    expect(previewText()).toBeNull();
    expect(screen.getByTestId("ask-user-question-submit")).toBeDisabled();
    fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
      target: { value: "A different layout" },
    });
    expect(screen.getByTestId("ask-user-question-submit")).toBeEnabled();
    expect(previewText()).toBeNull();
  });

  it("preselects the first option even when it has no preview", () => {
    renderLayoutQuestion([keepCurrent, twoPane, single]);

    expect(previewText()).toBeNull();
    expect(screen.getByLabelText(/Keep current/)).toBeChecked();
    expect(screen.getByTestId("ask-user-question-submit")).toBeEnabled();
  });

  it("shows multi-select previews only for checked options", () => {
    renderLayoutQuestion([twoPane, single, keepCurrent], true);
    expect(previewText()).toBeNull();
    expect(screen.queryAllByRole("checkbox", { checked: true })).toHaveLength(0);

    fireEvent.click(screen.getByLabelText(/Single/));
    expect(previewText()).toContain("[editor only]");
    expect(previewText()).not.toContain("[editor] | [output]");

    fireEvent.click(screen.getByLabelText(/Single/));
    expect(previewText()).toBeNull();
  });

  it("renders 'Submitted' with the answer summary in the responded state", () => {
    // After submit the card retains the response so the user (and
    // anyone scrolling history) can see what was chosen rather than
    // a generic "Approved" pill. ``content`` is the flat MCP map.
    render(
      <ApprovalCard
        elicitationId="elic_done"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview={sampleSinglePreview}
        requestedSchema={{}}
        status="responded"
        response={{
          action: "accept",
          content: { "Which framework?": "Vue" },
        }}
      />,
    );

    expect(screen.getByText(/Submitted/)).toBeDefined();
    expect(screen.getByText(/Vue/)).toBeDefined();
    // The user already answered, so the pending-tense gating message
    // ("wants to call AskUserQuestion") would read as if the prompt
    // were still outstanding.
    expect(screen.queryByText(/wants to call/)).toBeNull();
  });

  it("shows attachment-like answers as typed, and a session marker as a pill", () => {
    const { container } = render(
      <ApprovalCard
        elicitationId="elic_literal"
        message="Claude wants to call AskUserQuestion"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview=""
        requestedSchema={{}}
        status="responded"
        response={{
          action: "accept",
          content: {
            "Which framework?": "[Attached: /tmp/report.txt]",
            "Pick snacks": ["[Attached: /tmp/a.txt]", "plain"],
            "Any notes?":
              'Base it on the fix from [Session: "Fix CI" id=s_ci subagent=no]\n\n[Tagged sessions: read with sys_session_get_history]',
          },
        }}
        askUserQuestion={{
          questions: [
            { question: "Which framework?", multiSelect: false, options: [{ label: "React" }] },
            { question: "Pick snacks", multiSelect: true, options: [{ label: "Popcorn" }] },
            { question: "Any notes?", multiSelect: false, options: [{ label: "None" }] },
          ],
        }}
      />,
    );
    expect(container.textContent).toContain("[Attached: /tmp/report.txt]");
    expect(container.textContent).toContain("[Attached: /tmp/a.txt], plain");
    // A session marker in the same card is a pill, with its tool hint hidden.
    expect(screen.getByTestId("mention-pill")).toHaveTextContent("@Fix CI");
    expect(container.textContent).toContain("Base it on the fix from");
    expect(container.textContent).not.toContain("[Session:");
    expect(container.textContent).not.toContain("Tagged sessions");
  });

  describe("unsent answers across a remount", () => {
    const draftQuestions: ClaudeQuestion[] = [
      {
        question: "Pick a codename",
        header: "",
        options: [
          { label: "Alpha", description: "" },
          { label: "Bravo", description: "" },
        ],
        multiSelect: false,
      },
      {
        question: "Describe the rollout",
        header: "",
        options: [{ label: "Staged", description: "" }],
        multiSelect: false,
      },
    ];

    function pendingQuestionsCard(elicitationId: string, questions: ClaudeQuestion[]) {
      return (
        <ApprovalCard
          elicitationId={elicitationId}
          message="Claude wants to call AskUserQuestion"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          askUserQuestion={{ questions }}
        />
      );
    }

    function savedDraft(elicitationId: string, questions: ClaudeQuestion[]) {
      return getAskUserQuestionDraft(elicitationId, askUserQuestionSignature(questions));
    }

    function renderPendingQuestions(elicitationId: string, questions: ClaudeQuestion[]) {
      return render(pendingQuestionsCard(elicitationId, questions));
    }

    function answerFirstAndTypeSecond() {
      fireEvent.click(screen.getByLabelText("Bravo"));
      fireEvent.click(screen.getByTestId("ask-user-question-next"));
      fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
        target: { value: "Keep this partial answer" },
      });
    }

    function expectFreshCard() {
      expect(screen.getByTestId("ask-user-question-progress").textContent).toBe("Question 1 of 2:");
      expect(screen.getByLabelText("Alpha")).toBeChecked();
      expect(screen.getByLabelText("Bravo")).not.toBeChecked();
      fireEvent.click(screen.getByTestId("ask-user-question-next"));
      expect((screen.getByTestId("ask-user-question-custom-input") as HTMLInputElement).value).toBe(
        "",
      );
    }

    it("restores the carousel position, selection and typed text", () => {
      const first = renderPendingQuestions("elic_draft_restore", draftQuestions);
      answerFirstAndTypeSecond();
      first.unmount();

      renderPendingQuestions("elic_draft_restore", structuredClone(draftQuestions));

      expect(screen.getByTestId("ask-user-question-progress").textContent).toBe("Question 2 of 2:");
      expect((screen.getByTestId("ask-user-question-custom-input") as HTMLInputElement).value).toBe(
        "Keep this partial answer",
      );
      expect(
        (screen.getByTestId("ask-user-question-custom-toggle") as HTMLInputElement).checked,
      ).toBe(true);
      fireEvent.click(screen.getByTestId("ask-user-question-prev"));
      expect(screen.getByLabelText("Bravo")).toBeChecked();
    });

    it("starts fresh when a mounted card's questions change", () => {
      const first = renderPendingQuestions("elic_draft_replaced", draftQuestions);
      answerFirstAndTypeSecond();
      const [firstQuestion, ...rest] = draftQuestions;
      const replaced = [{ ...firstQuestion!, question: "Pick another codename" }, ...rest];

      first.rerender(pendingQuestionsCard("elic_draft_replaced", replaced));
      expect(screen.getByTestId("ask-user-question-progress").textContent).toBe("Question 1 of 2:");
      expect(screen.getByLabelText("Alpha")).toBeChecked();
      first.unmount();

      renderPendingQuestions("elic_draft_replaced", replaced);
      expectFreshCard();
    });

    it("keeps answers when an equivalent payload replaces the questions", () => {
      const card = renderPendingQuestions("elic_draft_equivalent", draftQuestions);
      answerFirstAndTypeSecond();
      clearAskUserQuestionDraft("elic_draft_equivalent");
      // The structured payload of the same prompt: no empty fields, other key order.
      const structured = draftQuestions.map(({ question, options, multiSelect }) => ({
        multiSelect,
        options: options.map(({ label }) => ({ label })),
        question,
      }));

      card.rerender(pendingQuestionsCard("elic_draft_equivalent", structured));

      expect((screen.getByTestId("ask-user-question-custom-input") as HTMLInputElement).value).toBe(
        "Keep this partial answer",
      );
      expect(savedDraft("elic_draft_equivalent", draftQuestions)).toBeUndefined();
    });

    it("keeps no draft for an untouched card with a prefilled text answer", () => {
      const prefilled: ClaudeQuestion[] = [
        {
          question: "Name the branch",
          options: [],
          multiSelect: false,
          textInput: { default: "main" },
        },
      ];
      renderPendingQuestions("elic_draft_prefilled", prefilled).unmount();

      expect(savedDraft("elic_draft_prefilled", prefilled)).toBeUndefined();
    });

    it("drops the draft once a restored card's answers are undone", () => {
      const regionQuestions: ClaudeQuestion[] = [
        {
          question: "Pick regions",
          header: "",
          options: [{ label: "eu-west", description: "" }],
          multiSelect: true,
        },
      ];
      const first = renderPendingQuestions("elic_draft_undone", regionQuestions);
      fireEvent.click(screen.getByLabelText("eu-west"));
      first.unmount();
      expect(savedDraft("elic_draft_undone", regionQuestions)).toBeDefined();

      renderPendingQuestions("elic_draft_undone", regionQuestions);
      fireEvent.click(screen.getByLabelText("eu-west"));

      expect(savedDraft("elic_draft_undone", regionQuestions)).toBeUndefined();
    });

    it.each([
      [
        "typed",
        () =>
          fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
            target: { value: "sk-not-for-storage" },
          }),
      ],
      ["chosen", () => fireEvent.click(screen.getByLabelText("Use another saved token"))],
    ])("does not keep a %s answer to a secret question", (how, answerSecret) => {
      const secretQuestions: ClaudeQuestion[] = [
        {
          id: "token",
          question: "Paste the API token",
          options: [{ label: "Use the saved token" }, { label: "Use another saved token" }],
          multiSelect: false,
          isSecret: true,
        },
        { id: "region", question: "Pick a region", options: [], multiSelect: false },
      ];
      const elicitationId = `elic_draft_secret_${how}`;
      const first = renderPendingQuestions(elicitationId, secretQuestions);
      answerSecret();
      expect(savedDraft(elicitationId, secretQuestions)).toBeUndefined();
      fireEvent.click(screen.getByTestId("ask-user-question-next"));
      fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
        target: { value: "eu-west" },
      });
      first.unmount();

      renderPendingQuestions(elicitationId, secretQuestions);

      expect((screen.getByTestId("ask-user-question-custom-input") as HTMLInputElement).value).toBe(
        "eu-west",
      );
      fireEvent.click(screen.getByTestId("ask-user-question-prev"));
      expect(screen.getByLabelText("Use the saved token")).toBeChecked();
      expect(screen.getByLabelText("Use another saved token")).not.toBeChecked();
      expect((screen.getByTestId("ask-user-question-custom-input") as HTMLInputElement).value).toBe(
        "",
      );
      expect(
        (screen.getByTestId("ask-user-question-custom-toggle") as HTMLInputElement).checked,
      ).toBe(false);
    });
  });
});

describe("ApprovalCard — ExitPlanMode plan review", () => {
  const samplePlan =
    "# Migration plan\n\nMove the parser into **its own module**.\n\n- step one\n- step two\n";
  const planProps = {
    message: "Claude wants to call **ExitPlanMode**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: `ExitPlanMode({"plan": "# Migration plan"})`,
    requestedSchema: {},
    exitPlanMode: {
      plan: samplePlan,
      planFilePath: "/Users/example/.claude/plans/migration.md",
    },
    // The server stamps the auto-mode hint on every plan card.
    allowAllEdits: true,
  } as const;

  beforeEach(() => {
    useChatStore.setState({ conversationId: "conv_abc", blocks: [] });
  });

  it("renders the plan as markdown with the three plan-review actions", async () => {
    // The structured `exitPlanMode` extra must drive a dedicated
    // plan card: markdown-rendered plan + the three native-dialog
    // actions — NOT the generic binary card with a raw JSON preview.
    render(
      <ApprovalCard elicitationId="elic_plan" status="pending" response={null} {...planProps} />,
    );

    expect(screen.getByText("Plan review")).toBeDefined();
    // Markdown parsed: the heading text renders as element content
    // (Streamdown parses async — wait for it). If the plan were
    // dumped as preformatted JSON, the literal "# Migration plan"
    // marker would appear instead of a parsed heading.
    expect(await screen.findByRole("heading", { name: "Migration plan" })).toBeDefined();
    expect(screen.getByRole("button", { name: /yes, and use auto mode/i })).toBeDefined();
    expect(screen.getByRole("button", { name: /yes, manually approve edits/i })).toBeDefined();
    expect(screen.getByRole("button", { name: /reject with feedback/i })).toBeDefined();
    // The generic binary buttons and the raw preview must NOT render.
    expect(screen.queryByRole("button", { name: /^approve$/i })).toBeNull();
    expect(screen.queryByText(/ExitPlanMode\(/)).toBeNull();
  });

  it("submits {accept, allow_all_edits} for 'Yes, and use auto mode'", () => {
    // Auto mode rides the same content flag as the edit-tool
    // affordance; the server echoes setMode→auto. A wrong shape
    // here means the plan executes but every edit re-prompts.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);
    render(
      <ApprovalCard
        elicitationId="elic_plan_auto"
        status="pending"
        response={null}
        {...planProps}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /yes, and use auto mode/i }));

    expect(submitSpy).toHaveBeenCalledWith("elic_plan_auto", "accept", {
      allow_all_edits: true,
    });
  });

  it("submits a plain accept for 'Yes, manually approve edits'", () => {
    // Plain accept must carry NO content — an accidental
    // allow_all_edits here would silently flip the session into
    // acceptEdits without the user choosing auto mode.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);
    render(
      <ApprovalCard
        elicitationId="elic_plan_manual"
        status="pending"
        response={null}
        {...planProps}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /yes, manually approve edits/i }));

    // Third arg is the content slot — explicitly undefined (no flags).
    expect(submitSpy).toHaveBeenCalledWith("elic_plan_manual", "accept", undefined);
  });

  it("reveals a feedback textarea and submits decline with the typed feedback", () => {
    // The feedback must reach the server as `content.feedback` — it
    // becomes the deny `message` Claude revises the plan against.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);
    render(
      <ApprovalCard
        elicitationId="elic_plan_reject"
        status="pending"
        response={null}
        {...planProps}
      />,
    );

    // No textarea until the reject action is chosen.
    expect(screen.queryByTestId("exit-plan-mode-feedback")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /reject with feedback/i }));
    const textarea = screen.getByPlaceholderText(/what should change/i);
    fireEvent.change(textarea, { target: { value: "Use a feature flag instead." } });
    fireEvent.click(screen.getByRole("button", { name: /reject plan/i }));

    expect(submitSpy).toHaveBeenCalledWith("elic_plan_reject", "decline", {
      feedback: "Use a feature flag instead.",
    });
  });

  it("submits a plain decline when the feedback is left empty", () => {
    // Whitespace-only feedback must not ship an empty `feedback`
    // string — the server would forward "" as the deny message.
    const submitSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ submitApproval: submitSpy } as Partial<
      ReturnType<typeof useChatStore.getState>
    >);
    render(
      <ApprovalCard
        elicitationId="elic_plan_reject_bare"
        status="pending"
        response={null}
        {...planProps}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /reject with feedback/i }));
    fireEvent.change(screen.getByPlaceholderText(/what should change/i), {
      target: { value: "   " },
    });
    fireEvent.click(screen.getByRole("button", { name: /reject plan/i }));

    expect(submitSpy).toHaveBeenCalledWith("elic_plan_reject_bare", "decline", undefined);
  });

  it("renders plan-specific responded labels and echoes rejection feedback", () => {
    // The responded pill must say what happened to the PLAN (and in
    // which mode), and a rejection must surface the feedback so the
    // chat history shows why the plan went back for revision.
    const { rerender } = render(
      <ApprovalCard
        elicitationId="elic_plan_done"
        status="responded"
        response={{ action: "accept", content: { allow_all_edits: true } }}
        {...planProps}
      />,
    );
    expect(screen.getByText("Plan approved · auto mode")).toBeDefined();

    rerender(
      <ApprovalCard
        elicitationId="elic_plan_done"
        status="responded"
        response={{ action: "accept" }}
        {...planProps}
      />,
    );
    expect(screen.getByText("Plan approved")).toBeDefined();
    // Same as an answered question: the plan was already reviewed, so
    // the verdict label stands alone without the pending-tense ask.
    expect(screen.queryByText(/wants to call/)).toBeNull();

    rerender(
      <ApprovalCard
        elicitationId="elic_plan_done"
        status="responded"
        response={{ action: "decline", content: { feedback: "Too risky, split it up." } }}
        {...planProps}
      />,
    );
    expect(screen.getByText("Plan rejected")).toBeDefined();
    expect(screen.getByTestId("plan-rejection-feedback").textContent).toContain(
      "Too risky, split it up.",
    );
  });
});

describe("ApprovalCard — file edit diff", () => {
  const editInput = {
    file_path: "/repo/config.py",
    old_string: "TIMEOUT = 30\nRETRIES = 3\n",
    new_string: "TIMEOUT = 60\nRETRIES = 3\n",
    replace_all: false,
  };
  const props = {
    elicitationId: "elic_edit",
    message: "Claude wants to call **Edit**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: `Edit(${JSON.stringify(editInput)})`,
    requestedSchema: {},
    status: "pending" as const,
    response: null,
  };

  it("shows a gated edit from the event stream as a diff in place of its JSON", () => {
    const events = parseEventLines([
      JSON.stringify({
        event: "response.elicitation_request",
        data: {
          type: "response.elicitation_request",
          elicitation_id: props.elicitationId,
          params: {
            mode: "form",
            message: props.message,
            phase: props.phase,
            policy_name: props.policyName,
            content_preview: props.contentPreview,
            requestedSchema: {},
            file_edit: { tool_name: "Edit", tool_input: editInput },
          },
        },
      }),
    ]);
    const bubble = buildBubbles(new BlockStream().reduceSync([...events]), null)[0];
    if (bubble.kind !== "assistant") throw new Error("Expected an assistant bubble");
    const item = bubble.items[0];
    if (item.kind !== "elicitation") throw new Error("Expected an elicitation card");

    const { container } = render(
      <TooltipProvider>
        <ElicitationCard item={item} />
      </TooltipProvider>,
    );

    expect(screen.getByText("+1").parentElement?.textContent).toBe("/repo/config.py+1-1");
    expect(container.textContent).toContain("-TIMEOUT = 30");
    expect(container.textContent).toContain("+TIMEOUT = 60");
    expect(container.textContent).not.toContain('"old_string"');
    expect(screen.getByRole("button", { name: /^approve$/i })).toBeInTheDocument();
  });

  it("shows a write over a file as its full content", () => {
    const content = "# Notes\n";
    const { container } = render(
      <TooltipProvider>
        <ApprovalCard
          {...props}
          message="Claude wants to call **Write**"
          contentPreview="Write({...})"
          fileEdit={{ toolName: "Write", toolInput: { file_path: "/repo/notes.md", content } }}
        />
      </TooltipProvider>,
    );

    expect(screen.getByText("/repo/notes.md (whole file written)")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy file" })).toBeInTheDocument();
    expect(container.textContent).toContain("# Notes");
  });

  it("says when an edit in a batch replaces every occurrence", () => {
    // WHY: the diff renders a replace-all edit the same as a single replacement.
    const edits = [
      { old_string: "a", new_string: "b" },
      { old_string: "c", new_string: "d" },
    ];
    const note = /replaces every occurrence/i;
    const renderBatch = (batch: Record<string, unknown>[]) =>
      render(
        <TooltipProvider>
          <ApprovalCard
            {...props}
            message="Claude wants to call **MultiEdit**"
            contentPreview="MultiEdit({...})"
            fileEdit={{
              toolName: "MultiEdit",
              toolInput: { file_path: "/repo/a.py", edits: batch },
            }}
          />
        </TooltipProvider>,
      );

    renderBatch(edits);
    expect(screen.queryByText(note)).toBeNull();
    cleanup();
    renderBatch([edits[0]!, { ...edits[1]!, replace_all: true }]);
    expect(screen.getByText(note)).toBeVisible();
  });

  it("shows the full request on demand", () => {
    render(
      <TooltipProvider>
        <ApprovalCard {...props} fileEdit={{ toolName: "Edit", toolInput: editInput }} />
      </TooltipProvider>,
    );

    expect(screen.queryByTestId("tool-value-view")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show request" }));
    expect(screen.getByTestId("tool-value-view")).toHaveTextContent("Replace allNo");
  });

  it("previews a long diff and expands it in full", () => {
    const oldLines = Array.from({ length: 120 }, (_, i) => `old ${i}`);
    const newLines = Array.from({ length: 120 }, (_, i) => `new ${i}`);
    const { container } = render(
      <TooltipProvider>
        <ApprovalCard
          {...props}
          fileEdit={{
            toolName: "Edit",
            toolInput: {
              file_path: "/repo/big.py",
              old_string: oldLines.join("\n"),
              new_string: newLines.join("\n"),
            },
          }}
        />
      </TooltipProvider>,
    );

    expect(container.textContent).not.toContain("+new 119");
    fireEvent.click(screen.getByRole("button", { name: "Expand" }));
    expect(container.textContent).toContain("+new 119");
  });

  it.each([
    { label: "no file edit", fileEdit: null },
    { label: "an unsupported tool", fileEdit: { toolName: "NotebookEdit", toolInput: editInput } },
    {
      label: "an edit with no change",
      fileEdit: { toolName: "Edit", toolInput: { ...editInput, new_string: editInput.old_string } },
    },
  ])("keeps the JSON preview for $label", ({ fileEdit }) => {
    const { container } = render(<ApprovalCard {...props} fileEdit={fileEdit} />);

    expect(container.textContent).toContain('"old_string"');
    expect(screen.queryByRole("button", { name: "Copy diff" })).toBeNull();
  });
});

describe("ApprovalCard — resolved-elsewhere pill", () => {
  const props = {
    elicitationId: "elic_auto",
    message: "Cursor wants approval to run a shell command",
    phase: "pre_tool_use",
    policyName: "cursor_native_permission",
    contentPreview: "Bash({})",
    requestedSchema: {},
    status: "responded",
    response: { action: "auto_resolved" },
  } as const;

  it("explains the status from the info icon's accessible label", () => {
    render(
      <TooltipProvider>
        <ApprovalCard {...props} />
      </TooltipProvider>,
    );

    expect(screen.getByText("Resolved elsewhere")).toBeDefined();
    const trigger = screen.getByLabelText(/answered outside this view/i);
    expect(trigger).toBeDefined();
    expect(trigger.getAttribute("aria-label")?.toLowerCase()).not.toBe("resolved elsewhere");
  });

  it("opens the explanation when the trigger takes keyboard focus", async () => {
    render(
      <TooltipProvider>
        <ApprovalCard {...props} />
      </TooltipProvider>,
    );

    const trigger = screen.getByLabelText(/answered outside this view/i);
    expect(trigger.getAttribute("tabindex")).toBe("0");
    fireEvent.focus(trigger);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(/answered outside this view/i);
  });
});

describe("ApprovalCard — cancel verdict", () => {
  it("renders a cancel as Cancelled, not Rejected", () => {
    // A prompt dismissed without a decision (turn aborted, prompt
    // withdrawn on another surface) is not a rejection — labelling it
    // "Rejected" implies a verdict the user never gave.
    render(
      <ApprovalCard
        elicitationId="elic_cancel"
        message="Claude wants to call **Bash**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Bash({})"
        requestedSchema={{}}
        status="responded"
        response={{ action: "cancel" }}
      />,
    );

    expect(screen.getByText(/Cancelled/)).toBeDefined();
    expect(screen.queryByText(/Rejected/)).toBeNull();
  });
});

describe("ApprovalCard — prompt expired", () => {
  it("says the prompt expired and how to resume instead of 'Resolved elsewhere'", () => {
    // The server's deferred clear fires when the hook stopped waiting and
    // nobody answered. "Resolved elsewhere" implied someone had, which
    // left the session looking ambiguously stuck.
    render(
      <ApprovalCard
        elicitationId="elic_expired"
        message="Claude wants to call **Bash**"
        phase="pre_tool_use"
        policyName="claude_native_permission"
        contentPreview="Bash({})"
        requestedSchema={{}}
        status="responded"
        response={{ action: "auto_resolved", reason: "unanswered" }}
      />,
    );

    expect(screen.getByText(/Prompt expired/)).toBeDefined();
    expect(screen.getByTestId("prompt-expired-hint").textContent).toContain(
      "Send a message to continue",
    );
    expect(screen.queryByText(/Resolved elsewhere/)).toBeNull();
  });

  it("keeps the neutral pill for an auto-resolve with no reason", () => {
    render(
      <TooltipProvider>
        <ApprovalCard
          elicitationId="elic_neutral"
          message="Claude wants to call **Bash**"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview="Bash({})"
          requestedSchema={{}}
          status="responded"
          response={{ action: "auto_resolved" }}
        />
      </TooltipProvider>,
    );

    expect(screen.getByText(/Resolved elsewhere/)).toBeDefined();
    expect(screen.queryByTestId("prompt-expired-hint")).toBeNull();
  });
});

describe("ElicitationCard — prompts mirrored from a sub-agent", () => {
  type ElicitationItem = Extract<RenderItem, { kind: "elicitation" }>;

  function elicitationItem(overrides: Partial<ElicitationItem> = {}): ElicitationItem {
    return {
      kind: "elicitation",
      itemId: null,
      elicitationId: "elic_child",
      targetSessionId: "conv_child",
      message: "Claude wants to call **Bash**",
      phase: "pre_tool_use",
      policyName: "claude_native_permission",
      contentPreview: "Bash({})",
      requestedSchema: {},
      status: "pending",
      response: null,
      ...overrides,
    };
  }

  function childSession(overrides: Partial<ChildSessionInfo> = {}): ChildSessionInfo {
    return {
      id: "conv_child",
      title: "claude-native:review",
      task_summary: "Review the auth change",
      tool: "claude-native",
      session_name: "review",
      labels: {},
      current_task_status: "in_progress",
      busy: true,
      last_message_preview: null,
      pending_elicitations_count: 1,
      ...overrides,
    };
  }

  function renderCard(
    item: ElicitationItem,
    cache: Record<string, ChildSessionInfo[]>,
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  ) {
    for (const [parentId, children] of Object.entries(cache)) {
      queryClient.setQueryData(childSessionsQueryKey(parentId), children);
    }
    return render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <TooltipProvider>
            <ElicitationCard item={item} />
          </TooltipProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  beforeEach(() => {
    useChatStore.setState({ conversationId: "conv_parent", blocks: [] });
  });

  it("names and links the child session on pending and responded cards", () => {
    // WHY: the parent can run a different harness than the child, so a card
    // tagged "Claude Code" in a Codex chat must say which sub-agent asked.
    const cache = { conv_parent: [childSession()] };
    const { unmount } = renderCard(elicitationItem(), cache);
    const requester = screen.getByTestId("approval-card-requester");
    expect(requester).toHaveTextContent("Requested by sub-agent Review the auth change");
    expect(within(requester).getByRole("link")).toHaveAttribute("href", "/c/conv_child");
    unmount();

    renderCard(
      elicitationItem({
        status: "responded",
        response: { action: "accept", content: { allow_auto_mode: true } },
      }),
      cache,
    );
    expect(screen.getByText("Approved · auto mode")).toBeDefined();
    expect(screen.getByTestId("approval-card-requester")).toHaveTextContent(
      "Requested by sub-agent Review the auth change",
    );
  });

  it("finds a deeper descendant in the cached tree", () => {
    renderCard(elicitationItem({ targetSessionId: "conv_grandchild" }), {
      conv_parent: [childSession()],
      conv_child: [
        childSession({ id: "conv_grandchild", task_summary: "Run the migration tests" }),
      ],
    });
    expect(screen.getByTestId("approval-card-requester")).toHaveTextContent(
      "Requested by sub-agent Run the migration tests",
    );
  });

  it("names a deeper descendant once its parent's list is cached after mount", () => {
    // WHY: deeper lists are only read from the cache; a card mounted before
    // the Agents rail loads them must still pick up the label.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderCard(
      elicitationItem({ targetSessionId: "conv_grandchild" }),
      { conv_parent: [childSession()] },
      queryClient,
    );
    expect(screen.getByTestId("approval-card-requester")).toHaveTextContent(
      "Requested by a sub-agent",
    );

    act(() => {
      queryClient.setQueryData(childSessionsQueryKey("conv_child"), [
        childSession({ id: "conv_grandchild", task_summary: "Run the migration tests" }),
      ]);
    });
    expect(screen.getByTestId("approval-card-requester")).toHaveTextContent(
      "Requested by sub-agent Run the migration tests",
    );
  });

  it("still links the sub-agent when its summary is not loaded", () => {
    renderCard(elicitationItem(), { conv_parent: [] });
    const requester = screen.getByTestId("approval-card-requester");
    expect(requester).toHaveTextContent("Requested by a sub-agent");
    expect(within(requester).getByRole("link")).toHaveAttribute("href", "/c/conv_child");
  });

  it("treats an empty label as missing", () => {
    // WHY: label fields fall through with ``??``, so an empty summary would
    // otherwise render an empty, invisible link.
    renderCard(elicitationItem(), { conv_parent: [childSession({ task_summary: "" })] });
    const requester = screen.getByTestId("approval-card-requester");
    expect(requester).toHaveTextContent("Requested by a sub-agent");
    expect(within(requester).getByRole("link")).toHaveTextContent("sub-agent");
  });

  it.each([
    { name: "no target", targetSessionId: null },
    { name: "the viewed session as target", targetSessionId: "conv_parent" },
  ])("omits the requester line for a prompt with $name", ({ targetSessionId }) => {
    renderCard(elicitationItem({ targetSessionId }), { conv_parent: [childSession()] });
    expect(screen.getByTestId("approval-card")).toBeDefined();
    expect(screen.queryByTestId("approval-card-requester")).toBeNull();
  });
});

describe("ApprovalCard — gating message emphasis", () => {
  const props = {
    elicitationId: "elic_emphasis",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'Bash({"command":"touch /tmp/probe"})',
    requestedSchema: {},
  } as const;

  it("shows the bridge's **tool name** bold without the markers, pending and responded", () => {
    // The hook publishes "<harness> wants to call **<tool>**"; the card must
    // not print that string verbatim, asterisks included.
    const message = "Claude wants to call **Bash**";
    const { rerender } = render(
      <ApprovalCard {...props} message={message} status="pending" response={null} />,
    );
    let card = screen.getByTestId("approval-card");
    expect(card.textContent).not.toContain("**");
    expect(within(card).getByText("Bash", { selector: "strong" })).toBeDefined();
    expect(within(card).getByText(/Claude wants to call/)).toBeDefined();

    rerender(
      <ApprovalCard
        {...props}
        message={message}
        status="responded"
        response={{ action: "decline" }}
      />,
    );
    card = screen.getByTestId("approval-card");
    expect(card.textContent).not.toContain("**");
    expect(within(card).getByText("Bash", { selector: "strong" })).toBeDefined();
  });

  it("leaves a policy prompt's raw command text verbatim", () => {
    // Policy ASK reasons embed the unescaped command the user is approving; the
    // full set of non-matching shapes lives in ElicitationMessage.test.tsx.
    const message = "Agent wants to call sys_os_shell('echo **x** y pkg/__init__.py'). Approve?";
    render(
      <ApprovalCard
        {...props}
        phase="tool_call"
        policyName="approve_shell_commands"
        message={message}
        status="pending"
        response={null}
      />,
    );
    const card = screen.getByTestId("approval-card");
    expect(within(card).getByText(message)).toBeDefined();
    expect(card.querySelector("strong, em")).toBeNull();
  });
});

describe("Kiro approval delivery", () => {
  const props = {
    elicitationId: "kiro-request",
    message: "Kiro wants approval for Running: pwd",
    phase: "pre_tool_use",
    policyName: "kiro_native_permission",
    contentPreview: "Running: pwd",
    requestedSchema: {},
    status: "pending" as const,
    response: null,
  };

  it("keeps sending distinct from delivered and retries only the current attempt", () => {
    const submit = vi.fn();
    const { rerender } = render(
      <MemoryRouter>
        <TooltipProvider>
          <ApprovalCard
            {...props}
            onSubmit={submit}
            nativeDelivery={{ state: "sending", attempt: "first", action: "accept" }}
          />
        </TooltipProvider>
      </MemoryRouter>,
    );
    expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /retry/i })).not.toBeInTheDocument();
    rerender(
      <MemoryRouter>
        <TooltipProvider>
          <ApprovalCard
            {...props}
            onSubmit={submit}
            nativeDelivery={{ state: "unconfirmed", attempt: "second", action: "accept" }}
          />
        </TooltipProvider>
      </MemoryRouter>,
    );
    expect(screen.getByText(/previous attempt may still be pending/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry sending approval" }));
    expect(submit).toHaveBeenCalledExactlyOnceWith("kiro-request", "accept", undefined, {
      native_delivery_attempt: "second",
    });
    rerender(
      <MemoryRouter>
        <TooltipProvider>
          <ApprovalCard
            {...props}
            status="responded"
            response={{ action: "auto_resolved" }}
            nativeDelivery={{ state: "unconfirmed", attempt: "second", action: "accept" }}
          />
        </TooltipProvider>
      </MemoryRouter>,
    );
    expect(screen.getByText("Resolved in Kiro")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /retry/i })).not.toBeInTheDocument();
  });

  it("retries a rejection without turning it into an approval", () => {
    const submit = vi.fn();
    render(
      <MemoryRouter>
        <TooltipProvider>
          <ApprovalCard
            {...props}
            onSubmit={submit}
            nativeDelivery={{ state: "unconfirmed", attempt: "reject-attempt", action: "decline" }}
          />
        </TooltipProvider>
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry sending rejection" }));
    expect(submit).toHaveBeenCalledExactlyOnceWith("kiro-request", "decline", undefined, {
      native_delivery_attempt: "reject-attempt",
    });
  });

  it("offers no retry in a read-only session", () => {
    render(
      <MemoryRouter>
        <TooltipProvider>
          <ApprovalCard
            {...props}
            onSubmit={vi.fn()}
            readOnly
            nativeDelivery={{ state: "unconfirmed", attempt: "second", action: "accept" }}
          />
        </TooltipProvider>
      </MemoryRouter>,
    );
    expect(screen.getByText(/previous attempt may still be pending/)).toBeVisible();
    expect(screen.getByText(/this request can't be answered here/)).toBeVisible();
    expect(screen.queryByRole("button", { name: /retry/i })).not.toBeInTheDocument();
  });
});

describe("question custom selection and editing", () => {
  it.each([false, true])(
    "retains edited text and selections across navigation (multi=%s)",
    async (multiSelect) => {
      const user = userEvent.setup();
      const submit = vi.fn().mockResolvedValue(undefined);
      useChatStore.setState({ conversationId: "conv_custom", submitApproval: submit });
      render(
        <ApprovalCard
          elicitationId="custom-focus"
          message="Choose"
          phase="pre_tool_use"
          policyName="claude_native_permission"
          contentPreview=""
          requestedSchema={{}}
          status="pending"
          response={null}
          askUserQuestion={{
            questions: [
              { question: "First", options: [{ label: "Preset" }], multiSelect },
              { question: "Second", options: [{ label: "Done" }], multiSelect: false },
            ],
          }}
        />,
      );
      expect(screen.getByRole("button", { name: "Prev" })).toBeDisabled();
      await user.click(screen.getByLabelText("Preset"));
      const toggle = screen.getByRole(multiSelect ? "checkbox" : "radio", {
        name: "Select custom answer",
      });
      const editor = screen.getByRole("textbox", { name: "Custom answer" });
      const selectionLabel = toggle.closest("label")!;
      expect(selectionLabel).not.toContainElement(editor);
      await user.click(editor);
      expect(editor).toHaveFocus();
      expect(toggle).not.toBeChecked();
      await user.click(selectionLabel);
      expect(toggle).toBeChecked();
      expect(editor).toHaveFocus();
      if (multiSelect) {
        await user.click(selectionLabel);
        expect(toggle).not.toBeChecked();
        expect(editor).not.toHaveFocus();
        await user.click(selectionLabel);
        expect(toggle).toBeChecked();
      }
      await user.keyboard("Custom text");
      expect(editor).toHaveValue("Custom text");
      await user.click(editor);
      expect(editor).toHaveFocus();
      expect(toggle).toBeChecked();
      expect(submit).not.toHaveBeenCalled();
      await user.click(screen.getByRole("button", { name: "Next" }));
      expect(screen.getByLabelText("Done")).toBeChecked();
      expect(screen.getByRole("button", { name: "Submit" })).toBeEnabled();
      await user.click(screen.getByLabelText("Done"));
      await user.click(screen.getByRole("button", { name: "Prev" }));
      expect(screen.getByRole("textbox", { name: "Custom answer" })).toHaveValue("Custom text");
      expect(screen.getByTestId("ask-user-question-custom-toggle")).toBeChecked();
      expect(screen.getByLabelText("Preset").matches(":checked")).toBe(multiSelect);
      await user.click(screen.getByRole("button", { name: "Next" }));
      await user.click(screen.getByRole("button", { name: "Submit" }));
      expect(submit).toHaveBeenCalledExactlyOnceWith("custom-focus", "accept", {
        First: multiSelect ? ["Preset", "Custom text"] : "Custom text",
        Second: "Done",
      });
    },
  );
});

describe("ApprovalCard — answers that didn't reach the server", () => {
  const framework = {
    id: "framework",
    question: "Which framework?",
    multiSelect: false,
    options: [{ label: "React" }, { label: "Vue" }],
  };
  const approvalCard = (props: Partial<ComponentProps<typeof ApprovalCard>> = {}) => (
    <ApprovalCard
      elicitationId="elic_x"
      message="Approve running rm -rf /tmp/cache?"
      phase="tool_call"
      policyName="approve_shell_commands"
      contentPreview="rm -rf /tmp/cache"
      requestedSchema={{}}
      status="pending"
      response={null}
      {...props}
    />
  );

  it("gives a read-only viewer no answer controls, and keeps the request readable", () => {
    render(approvalCard({ answerable: false }));

    expect(screen.getByText(/Approve running rm -rf/)).toBeInTheDocument();
    expect(screen.getByText("rm -rf /tmp/cache")).toBeInTheDocument();
    expect(
      screen.getByText("Only people with edit access can answer this request."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /approve/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /reject/i })).toBeNull();
  });

  it("shows a read-only viewer a question and its options without inputs or Submit", () => {
    render(
      approvalCard({
        elicitationId: "elic_ro_q",
        message: "Pick one",
        answerable: false,
        askUserQuestion: { questions: [framework] },
      }),
    );

    const questions = screen.getByTestId("approval-card-questions");
    expect(within(questions).getByText("Which framework?")).toBeInTheDocument();
    expect(within(questions).getByText("React")).toBeInTheDocument();
    expect(within(questions).getByText("Vue")).toBeInTheDocument();
    expect(screen.queryByRole("radio")).toBeNull();
    expect(screen.queryByRole("button", { name: /submit|cancel/i })).toBeNull();
    expect(
      screen.getByText("Only people with edit access can answer this request."),
    ).toBeInTheDocument();
  });

  it("says a send failed offline and resends the same verdict on Retry", () => {
    const onSubmit = vi.fn();
    render(approvalCard({ onSubmit, sendFailure: { reason: "offline", action: "accept" } }));

    expect(screen.getByTestId("approval-send-failure")).toHaveTextContent(
      "Not sent. You're offline.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onSubmit).toHaveBeenCalledExactlyOnceWith("elic_x", "accept", undefined, undefined);
  });

  it("says a send failed for another reason, and offers Retry", () => {
    render(
      approvalCard({ onSubmit: vi.fn(), sendFailure: { reason: "failed", action: "decline" } }),
    );

    expect(screen.getByTestId("approval-send-failure")).toHaveTextContent(
      "Not sent. Couldn't send.",
    );
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("treats a refused send as read-only, with no Retry, and keeps the request readable", () => {
    render(
      approvalCard({ onSubmit: vi.fn(), sendFailure: { reason: "forbidden", action: "accept" } }),
    );

    expect(screen.getByText(/Approve running rm -rf/)).toBeInTheDocument();
    expect(screen.getByText("rm -rf /tmp/cache")).toBeInTheDocument();
    expect(
      screen.getByText("Only people with edit access can answer this request."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("button", { name: /approve/i })).toBeNull();
  });

  it("keeps the chosen answer in the question form when its send fails", () => {
    const onSubmit = vi.fn();
    const question = (sendFailure: ComponentProps<typeof ApprovalCard>["sendFailure"]) =>
      approvalCard({
        elicitationId: "elic_q",
        message: "Pick one",
        askUserQuestion: { questions: [framework] },
        onSubmit,
        sendFailure,
      });
    const { rerender } = render(question(null));
    fireEvent.click(screen.getByLabelText("Vue"));

    rerender(question({ reason: "offline", action: "accept", content: { framework: "Vue" } }));
    expect(screen.getByLabelText("Vue")).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onSubmit).toHaveBeenCalledExactlyOnceWith(
      "elic_q",
      "accept",
      { framework: "Vue" },
      undefined,
    );
  });
});

describe("ApprovalCard — unconfirmed native delivery and answers that didn't reach the server", () => {
  const unconfirmed = {
    state: "unconfirmed" as const,
    attempt: "retry-1",
    action: "accept" as const,
  };
  const nativeCard = (props: Partial<ComponentProps<typeof ApprovalCard>> = {}) => (
    <ApprovalCard
      elicitationId="elic_native"
      message="Approve running rm -rf /tmp/cache?"
      phase="tool_call"
      policyName="approve_shell_commands"
      contentPreview="rm -rf /tmp/cache"
      requestedSchema={{}}
      status="pending"
      response={null}
      nativeDelivery={unconfirmed}
      {...props}
    />
  );

  it("gives a read-only viewer no retry for an unconfirmed native delivery, and keeps the request readable", () => {
    render(nativeCard({ answerable: false }));

    expect(screen.getByText(/Approve running rm -rf/)).toBeInTheDocument();
    expect(
      screen.getByText("Only people with edit access can answer this request."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /retry sending/i })).toBeNull();
  });

  it("treats a forbidden retry of an unconfirmed native delivery as read-only", () => {
    render(
      nativeCard({ onSubmit: vi.fn(), sendFailure: { reason: "forbidden", action: "accept" } }),
    );

    expect(
      screen.getByText("Only people with edit access can answer this request."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /retry/i })).toBeNull();
  });

  it("shows the offline notice on an unconfirmed native delivery, with one Retry that resends the verdict", () => {
    const onSubmit = vi.fn();
    render(nativeCard({ onSubmit, sendFailure: { reason: "offline", action: "accept" } }));

    expect(screen.getByTestId("approval-send-failure")).toHaveTextContent(
      "Not sent. You're offline.",
    );
    // The native retry is the only retry control, so the notice adds no second one.
    expect(screen.getAllByRole("button", { name: /retry/i })).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Retry sending approval" }));
    // The native retry carries the delivery attempt, as every native verdict does.
    expect(onSubmit).toHaveBeenCalledExactlyOnceWith("elic_native", "accept", undefined, {
      native_delivery_attempt: "retry-1",
    });
  });
});

describe("ApprovalCard — shell command and working directory", () => {
  const props = {
    elicitationId: "elic_bash",
    message: "Claude wants to call **Bash**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    requestedSchema: {},
    status: "pending" as const,
    response: null,
  };
  const multiLineCommand = "git add web\ngit commit -m 'wip'";

  it("shows the whole command with real line breaks, not the JSON preview", () => {
    const contentPreview = `Bash(${JSON.stringify({ command: multiLineCommand })})`;
    render(<ApprovalCard {...props} contentPreview={contentPreview} />);

    const command = screen.getByTestId("approval-card-command");
    expect(command.textContent).toBe(multiLineCommand);
    expect(screen.queryByTestId("approval-card-command-truncated")).toBeNull();
    expect(screen.queryByText(/"command"/)).toBeNull();
  });

  it("says the command was cut short when its preview ends early", () => {
    const contentPreview = 'Bash({"command": "echo one\\ntwo and more';
    render(<ApprovalCard {...props} contentPreview={contentPreview} />);

    expect(screen.getByTestId("approval-card-command").textContent).toBe("echo one\ntwo and more");
    expect(screen.getByTestId("approval-card-command-truncated")).toHaveTextContent(
      "The command was cut off in the request",
    );
  });

  it("keeps the received preview when no command can be recovered from it", () => {
    render(<ApprovalCard {...props} contentPreview={'Bash({"description": "Lists the fi'} />);

    expect(screen.queryByTestId("approval-card-command")).toBeNull();
    expect(screen.getByText(/"description"/)).toBeInTheDocument();
    expect(screen.getByTestId("approval-card-command-truncated")).toBeInTheDocument();
  });

  it("shows the request's other fields, including a sandbox override", () => {
    const contentPreview = `Bash(${JSON.stringify({
      command: "printf review-check",
      dangerouslyDisableSandbox: true,
    })})`;
    render(<ApprovalCard {...props} contentPreview={contentPreview} />);

    expect(screen.getByTestId("approval-card-sandbox-disabled")).toHaveTextContent(
      "Runs outside the sandbox.",
    );
    expect(screen.getByText("dangerouslyDisableSandbox")).toBeInTheDocument();
    expect(screen.getByText("true")).toBeInTheDocument();
    expect(screen.queryByTestId("approval-card-command-truncated")).toBeNull();
  });

  it("says a later field was cut off when the command itself is whole", () => {
    render(
      <ApprovalCard
        {...props}
        contentPreview={'Bash({"command": "ls", "description": "Lists the fi'}
      />,
    );

    expect(screen.getByTestId("approval-card-command").textContent).toBe("ls");
    expect(screen.queryByTestId("approval-card-command-truncated")).toBeNull();
    expect(screen.getByTestId("approval-card-request-truncated")).toBeInTheDocument();
    expect(screen.getByTestId("approval-card-request-text")).toHaveTextContent('"description"');
  });

  it("shows the working directory on other Claude prompts too, not only shell commands", () => {
    render(
      <ApprovalCard
        {...props}
        message="Claude wants to call **Edit**"
        contentPreview={`Edit(${JSON.stringify({ file_path: "/work/project/a.py" })})`}
        cwd="/work/project"
      />,
    );

    expect(screen.getByTestId("approval-card-cwd")).toHaveTextContent("cwd: /work/project");
    expect(screen.queryByTestId("approval-card-command")).toBeNull();
  });

  it("carries the working directory from a streamed prompt to the chat card", () => {
    const contentPreview = `Bash(${JSON.stringify({ command: "ls" })})`;
    const events = parseEventLines([
      JSON.stringify({
        event: "response.elicitation_request",
        data: {
          type: "response.elicitation_request",
          elicitation_id: props.elicitationId,
          params: {
            mode: "form",
            message: props.message,
            phase: props.phase,
            policy_name: props.policyName,
            content_preview: contentPreview,
            requestedSchema: {},
            cwd: "/work/project",
          },
        },
      }),
    ]);
    const bubble = buildBubbles(new BlockStream().reduceSync([...events]), null)[0];
    if (bubble.kind !== "assistant") throw new Error("Expected an assistant bubble");
    const item = bubble.items[0];
    if (item.kind !== "elicitation") throw new Error("Expected an elicitation card");

    render(
      <TooltipProvider>
        <ElicitationCard item={item} />
      </TooltipProvider>,
    );

    expect(screen.getByTestId("approval-card-cwd")).toHaveTextContent("cwd: /work/project");
  });
});

describe("ApprovalCard — automation change review", () => {
  const STORED_TASK = {
    id: "st_review",
    name: "Nightly triage",
    prompt: "Triage new issues.\nLabel each by area.\nPost a summary.",
    rrule: "FREQ=DAILY;BYHOUR=9",
    owner_user_id: "owner@example.com",
    agent_id: "ag_1",
    timezone: "UTC",
    permission_mode: null,
    created_at: 1_700_000_000,
    updated_at: 1_700_000_100,
    model_override: null,
    reasoning_effort: null,
    workspace: null,
    host_id: null,
    execution_target: "connected_host",
    state: "active",
    last_run_at: null,
    last_run_conversation_id: null,
  };
  const NEW_INSTRUCTIONS = "Triage new issues.\nLabel each by team.\nPost a summary.";
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  // The card text the policy engine writes for a scheduled-task create or update.
  function reviewMessage(
    request: string,
    permission: string,
    settings: string,
    instructions = NEW_INSTRUCTIONS,
  ) {
    return [
      `__check_scheduled_task_change: Agent wants to ${request}.`,
      `Task permission setting: ${permission}`,
      `Settings: ${settings}`,
      "Full automation instructions:",
      instructions,
      "Approve?",
    ].join("\n");
  }

  function renderReview(
    message: string,
    status: "pending" | "responded" = "pending",
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  ) {
    render(
      <QueryClientProvider client={queryClient}>
        <ApprovalCard
          elicitationId="elic_task_change"
          message={message}
          phase="tool_call"
          policyName="__check_scheduled_task_change"
          contentPreview='{"arguments": {"prompt": "Triage new issues."}}'
          requestedSchema={{}}
          status={status}
          response={status === "pending" ? null : { action: "accept" }}
        />
      </QueryClientProvider>,
    );
    return queryClient;
  }

  function storedTaskResponse(status = 200, task: object = STORED_TASK) {
    return new Response(JSON.stringify(status === 200 ? task : { detail: "Not found" }), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  }

  it("shows a pending update's changes to the stored task, with the full text on demand", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    // A copy read before an earlier change to the task.
    fetchMock.mockResolvedValueOnce(
      storedTaskResponse(200, { ...STORED_TASK, prompt: NEW_INSTRUCTIONS }),
    );
    await queryClient.fetchQuery({
      queryKey: scheduledTaskKey("st_review"),
      queryFn: () => getScheduledTask("st_review"),
    });
    let answer: (response: Response) => void = () => undefined;
    fetchMock.mockReturnValue(
      new Promise<Response>((resolve) => {
        answer = resolve;
      }),
    );
    renderReview(
      reviewMessage(
        "update scheduled task st_review",
        "approve-for-me (skips approval prompts, so unattended runs act without asking)",
        "agent_id=ag_1, rrule=FREQ=DAILY;BYHOUR=17, permission_mode=approve-for-me",
      ),
      "pending",
      queryClient,
    );

    const fullText = /Label each by team\.\s+Post a summary\./;
    // Opened while the stored task loads, the full text stays open once the changes show.
    await userEvent.click(screen.getByRole("button", { name: "Show full instructions" }));
    expect(screen.queryByTestId("scheduled-task-changes")).toBeNull();
    answer(storedTaskResponse());
    const diff = await screen.findByTestId("scheduled-task-change-diff");
    expect(screen.getByText(fullText)).toBeInTheDocument();
    const changedLines = [...diff.querySelectorAll("[data-kind=removed], [data-kind=added]")];
    expect(changedLines.map((line) => line.textContent)).toEqual([
      "− Label each by area.",
      "+ Label each by team.",
    ]);
    const changes = screen.getByTestId("scheduled-task-changes");
    expect(changes).toHaveTextContent("Permission mode: agent default → approve-for-me");
    expect(changes).toHaveTextContent("Schedule: Every day at 9:00 AM → Every day at 5:00 PM");
    expect(changes).toHaveTextContent("Unchanged: Time zone, Agent, Machine");
    expect(String(fetchMock.mock.calls[1]?.[0])).toContain("/v1/scheduled-tasks/st_review");
    // The review cuts long settings, so the request stays one click away.
    expect(screen.queryByText(/"arguments"/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Show request" }));
    expect(screen.getByText(/"arguments"/)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Show full instructions" }));
    expect(screen.queryByText(fullText)).toBeNull();
  });

  it.each([
    {
      case: "a name that holds another setting",
      settings: "name=Nightly, timezone=Asia/Tokyo",
      rows: ["Unchanged: Permission mode, Schedule, Agent, Machine"],
    },
    {
      case: "a repeated setting",
      settings: "agent_id=ag_1, agent_id=ag_2",
      rows: ["Unchanged: Permission mode"],
    },
    // The server pins an unpinned task to the host of the session it continues.
    {
      case: "a continued session",
      settings: "session_mode=continue, session_id=conv_2",
      rows: ["Unchanged: Permission mode, Schedule, Time zone, Agent"],
    },
    {
      case: "a continued session on an unpinned host",
      settings: "execution_target=connected_host, session_mode=continue, session_id=conv_2",
      rows: ["Unchanged: Permission mode, Schedule, Time zone, Agent"],
    },
    {
      case: "the session the task continues",
      settings: "agent_id=ag_1",
      stored: { session_mode: "continue", session_id: "conv_1" },
      rows: ["Unchanged: Permission mode, Schedule, Time zone, Agent"],
    },
    {
      case: "a workspace holding a session setting",
      settings: "workspace=/srv/repo, session_id=None",
      stored: { session_mode: "continue", session_id: "conv_1" },
      rows: ["Unchanged: Permission mode, Schedule, Time zone, Agent"],
    },
    {
      case: "a workspace holding a target setting",
      settings: "workspace=/w, execution_target=managed_sandbox",
      stored: { host_id: "host_laptop" },
      rows: ["Unchanged: Permission mode, Schedule, Time zone, Agent"],
    },
    {
      case: "a new workspace for a reminder in its session's sandbox",
      settings: "workspace=https://example.com/other.git",
      stored: {
        kind: "reminder",
        execution_target: "managed_sandbox",
        host_id: "host_sandbox",
        workspace: "https://example.com/repo.git",
      },
      rows: ["Unchanged: Permission mode, Schedule, Time zone, Agent"],
    },
  ])("leaves out settings that $case makes ambiguous", async ({ settings, stored, rows }) => {
    fetchMock.mockResolvedValue(storedTaskResponse(200, { ...STORED_TASK, ...stored }));
    renderReview(
      reviewMessage(
        "update scheduled task st_review",
        "agent default (no task override)",
        `${settings}, permission_mode=None`,
      ),
    );

    const changes = await screen.findByTestId("scheduled-task-changes");
    const shown = within(changes)
      .getAllByRole("listitem")
      .map((row) => row.textContent);
    expect(shown).toEqual(rows);
  });

  const HOSTS = [
    { host_id: "host_laptop", name: "Laptop", owner: "owner@example.com", status: "online" },
    { host_id: "host_build", name: "Build box", owner: "owner@example.com", status: "offline" },
  ];
  it.each([
    {
      case: "a move to another host by name",
      settings: "host_id=host_build",
      row: "Machine: Laptop → Build box",
    },
    {
      case: "a move to a sandbox",
      settings: "execution_target=managed_sandbox",
      row: "Machine: Laptop → New Sandbox",
    },
    {
      case: "rules that read the same in words",
      settings: "rrule=FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
      row: "Schedule: FREQ=DAILY;BYHOUR=9 → FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
    },
    // The store keeps them.
    {
      case: "a schedule and time zone set to null as unchanged",
      settings: "rrule=None, timezone=None",
      row: "Unchanged: Permission mode, Schedule, Time zone, Agent, Machine",
    },
  ])("shows $case", async ({ settings, row }) => {
    fetchMock.mockImplementation(async (url: string) =>
      url.endsWith("/v1/hosts")
        ? new Response(JSON.stringify({ hosts: HOSTS }), { status: 200 })
        : storedTaskResponse(200, { ...STORED_TASK, host_id: "host_laptop" }),
    );
    renderReview(
      reviewMessage(
        "update scheduled task st_review",
        "agent default (no task override)",
        settings,
      ),
    );

    const changes = await screen.findByTestId("scheduled-task-changes");
    await waitFor(() => expect(within(changes).getAllByRole("listitem")[0]).toHaveTextContent(row));
  });

  it("folds a saved workflow's run that a new agent may rewrite", async () => {
    const run = '/workflow Run the saved workflow "Triage" (ID 0123456789abcdef0123456789abcdef).';
    fetchMock.mockResolvedValue(storedTaskResponse(200, { ...STORED_TASK, prompt: run }));
    renderReview(
      reviewMessage(
        "update scheduled task st_review",
        "agent default (no task override)",
        "agent_id=ag_2",
        run,
      ),
    );

    const changes = await screen.findByTestId("scheduled-task-changes");
    expect(changes).toHaveTextContent("Agent: ag_1 → ag_2");
    expect(changes).not.toHaveTextContent("The instructions are unchanged.");
    expect(screen.getByTestId("scheduled-task-instructions-start")).toHaveTextContent(run);
  });

  const JOINED_REVIEW = reviewMessage("update scheduled task st_review", "auto", "agent_id=ag_1");
  it.each([
    {
      case: "joined with another policy's reason",
      message: `${JOINED_REVIEW}; custom_policy: The agent wants to spend over $10.\nApprove?`,
      shown: /Approve\?; custom_policy: The agent/,
    },
    {
      case: "whose instructions repeat its marks",
      message: reviewMessage(
        "update scheduled task st_review",
        "auto",
        "agent_id=ag_1",
        "Triage new issues.\nFull automation instructions:\nPost a summary.",
      ),
      shown: /Full automation instructions:\s+Post a summary\./,
    },
  ])("shows a review $case as the server wrote it", ({ message, shown }) => {
    renderReview(message);

    expect(fetchMock).not.toHaveBeenCalled();
    expect(screen.queryByTestId("scheduled-task-instructions-start")).toBeNull();
    expect(screen.getByText(shown)).toBeInTheDocument();
  });

  it.each([
    {
      case: "a create",
      request: "create scheduled task 'Nightly triage'",
      status: "pending" as const,
      stored: null,
    },
    {
      case: "an update to a task it can't read",
      request: "update scheduled task st_review",
      status: "pending" as const,
      stored: 404,
    },
    {
      case: "an answered update",
      request: "update scheduled task st_review",
      status: "responded" as const,
      stored: null,
    },
    {
      case: "an update whose prompt the server writes",
      request: "update scheduled task st_review",
      status: "pending" as const,
      stored: null,
      lead: "Runs its saved workflow. The server writes the prompt that runs it, keeping the specifics of the current prompt below.\n",
    },
  ])("folds the instructions of $case", async ({ request, status, stored, lead = "" }) => {
    if (stored !== null) fetchMock.mockImplementation(async () => storedTaskResponse(stored));
    const queryClient = renderReview(
      reviewMessage(
        request,
        "agent default (no task override)",
        "agent_id=ag_1",
        `${lead}${NEW_INSTRUCTIONS}`,
      ),
      status,
    );

    if (stored !== null) {
      // The read fails for good, so it isn't asked again.
      await vi.waitFor(() =>
        expect(queryClient.getQueryState(scheduledTaskKey("st_review"))?.status).toBe("error"),
      );
      expect(fetchMock).toHaveBeenCalledOnce();
      expect(screen.getByText(/Couldn't load this automation/)).toBeInTheDocument();
    } else expect(fetchMock).not.toHaveBeenCalled();
    const start = await screen.findByTestId("scheduled-task-instructions-start");
    expect(start).toHaveClass("line-clamp-3");
    expect(screen.queryByTestId("scheduled-task-change-diff")).toBeNull();
    expect(screen.getByText(`Agent wants to ${request}.`, { exact: false })).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Show full instructions" }));
    expect(screen.queryByTestId("scheduled-task-instructions-start")).toBeNull();
    expect(screen.getByText(/Label each by team\.\s+Post a summary\./)).toBeInTheDocument();
  });
});
