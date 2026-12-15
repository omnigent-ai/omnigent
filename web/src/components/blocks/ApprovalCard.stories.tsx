import type { Meta, StoryObj } from "@storybook/react-vite";
import type { ShellCommandApproval } from "@/lib/types";
import { ApprovalCard } from "./ApprovalCard";

const meta = {
  title: "Components/Blocks/ApprovalCard",
  component: ApprovalCard,
  tags: ["visual-snapshot"],
  args: {
    elicitationId: "elicitation-story",
    requestedSchema: {},
    status: "pending",
    response: null,
    onSubmit: () => undefined,
  },
} satisfies Meta<typeof ApprovalCard>;

export default meta;
type Story = StoryObj<typeof meta>;

export const PolicyApproval: Story = {
  args: {
    message: "Allow the agent to remove the generated cache directory?",
    phase: "tool_call",
    policyName: "approve_shell_commands",
    contentPreview: 'Bash({"command":"rm -rf .cache/generated"})',
  },
};

const shellPolicyReason =
  "blast_radius: High-blast-radius command needs approval. Operation: git push publishes " +
  "commits to a remote. Triggered by statement 3 of 3: 'git push origin fix/login-redirect'.";
const shellPolicyCommand = "cd web && pnpm test && git push origin fix/login-redirect";
const shellPolicyArgs = {
  message: shellPolicyReason,
  phase: "tool_call",
  policyName: "blast_radius",
  contentPreview: JSON.stringify({ command: shellPolicyCommand }),
};
const shellCommand: ShellCommandApproval = {
  source: "policy",
  command: shellPolicyCommand,
  purpose: null,
  cwd: "/workspace/omnigent",
  fields: [],
  sandboxDisabled: false,
  targets: [],
  targetsOmitted: 0,
  trigger: { start: 23, end: 57 },
};

export const PolicyShellCommand: Story = {
  // Out of visual snapshots until it has a committed baseline.
  tags: ["!visual-snapshot"],
  args: { ...shellPolicyArgs, shellCommand },
};

export const PolicyShellCommandWithPurpose: Story = {
  tags: ["!visual-snapshot"],
  args: {
    ...shellPolicyArgs,
    shellCommand: {
      ...shellCommand,
      purpose: "Publish the login redirect fix so the reviewer can see it on the PR.",
      fields: [{ name: "timeout", value: "120" }],
    },
  },
};

const shellDeleteCommand = "cd tmp_sparse_test && rm -rf portfolio-analytics-projects";

export const PolicyShellDelete: Story = {
  tags: ["!visual-snapshot"],
  args: {
    ...shellPolicyArgs,
    message:
      "blast_radius: High-blast-radius command needs approval. Operation: recursive rm deletes " +
      "a directory tree. Triggered by statement 2 of 2: 'rm -rf portfolio-analytics-projects', " +
      "which deletes 'tmp_sparse_test/portfolio-analytics-projects' (relative to where the " +
      "command starts).",
    contentPreview: JSON.stringify({ command: shellDeleteCommand }),
    shellCommand: {
      ...shellCommand,
      command: shellDeleteCommand,
      purpose: "Remove the scratch checkout left by the sparse-checkout test.",
      targets: [
        {
          path: "/workspace/omnigent/tmp_sparse_test/portfolio-analytics-projects",
          resolved: true,
        },
      ],
      trigger: { start: 22, end: 57 },
    },
  },
};

export const NativeBashPermission: Story = {
  tags: ["!visual-snapshot"],
  args: {
    message: "Claude wants to call **Bash**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: `Bash(${JSON.stringify({ command: shellPolicyCommand })})`,
    shellCommand: {
      ...shellCommand,
      source: "native",
      purpose: "Run the web tests, then push the branch",
      fields: [{ name: "timeout", value: "120000" }],
      trigger: null,
    },
  },
};

export const NativeEditPermission: Story = {
  args: {
    message: "Claude wants to update the authentication callback.",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'Edit({"file_path":"src/auth/callback.ts"})',
    allowAllEdits: true,
  },
};

const editDiffInput = {
  file_path: "src/auth/callback.ts",
  old_string: [
    "export async function handleCallback(code: string) {",
    "  const token = await exchange(code);",
    "  return token;",
    "}",
  ].join("\n"),
  new_string: [
    "export async function handleCallback(code: string, state: string) {",
    "  verifyState(state);",
    "  const token = await exchange(code);",
    "  return token;",
    "}",
  ].join("\n"),
  replace_all: false,
};

export const NativeEditDiff: Story = {
  // Out of visual snapshots until it has a committed baseline.
  tags: ["!visual-snapshot"],
  args: {
    message: "Claude wants to call **Edit**",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: `Edit(${JSON.stringify(editDiffInput)})`,
    fileEdit: { toolName: "Edit", toolInput: editDiffInput },
    allowAllEdits: true,
  },
};

export const AutoModePermission: Story = {
  args: {
    message: "Claude wants to run the project tests.",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'Bash({"command":"pnpm test"})',
    allowAutoMode: true,
    rememberScope: { tool: "Bash" },
  },
};

export const RememberWebDomain: Story = {
  args: {
    message: "Claude wants to fetch the Storybook documentation.",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'WebFetch({"url":"https://storybook.js.org/docs"})',
    rememberScope: { tool: "WebFetch", host: "storybook.js.org" },
  },
};

export const CodexCommand: Story = {
  args: {
    message: "Codex wants to run the focused frontend checks.",
    phase: "codex_command_approval",
    policyName: "codex_native_command_approval",
    contentPreview: "",
    codexCommand: {
      command: "pnpm --filter web run type-check",
      cwd: "/workspace/omnigent",
      reason: "Verify the new component stories compile.",
      execPolicyAmendment: ["pnpm", "--filter", "web"],
      requestFingerprint: "example-request-fingerprint",
    },
  },
};

// A multi-line heredoc rule prefix stays one line tall and ends in an ellipsis.
export const CodexCommandLongPrefix: Story = {
  args: {
    message: "Codex wants to run a remote diagnostics script.",
    phase: "codex_command_approval",
    policyName: "codex_native_command_approval",
    contentPreview: "",
    codexCommand: {
      command:
        "/bin/zsh -lc \"ssh build-host python3.12 - <<'PY'\nimport json, platform\nprint(json.dumps({'python': platform.python_version()}))\nPY\"",
      cwd: "/workspace/omnigent",
      reason: "Check the Python version on the build host.",
      execPolicyAmendment: [
        "/bin/zsh",
        "-lc",
        "ssh build-host python3.12 - <<'PY'\nimport json, platform\nprint(json.dumps({'python': platform.python_version()}))\nPY",
      ],
      requestFingerprint: "example-request-fingerprint",
    },
  },
};

export const AntigravityLongPattern: Story = {
  args: {
    message: "Antigravity wants to run a command.",
    phase: "agy_permission",
    policyName: "agy_native_permission",
    contentPreview: "",
    agyPermission: {
      actionDescription: "Running the release checks",
      alwaysAllowPattern:
        "python3 scripts/release_checks.py --manifest dist/manifest.json --verify-signatures --strict --report reports/release-checks.json --fail-on-warning",
    },
  },
};

export const SubmittedAnswers: Story = {
  args: {
    message: "Claude asked how the visual tests should run.",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: "",
    status: "responded",
    askUserQuestion: {
      questions: [
        {
          id: "renderer",
          question: "Which renderer should capture the stories?",
          header: "Renderer",
          multiSelect: false,
          options: [{ label: "Pinned Chromium", description: "Use the CI container." }],
        },
        {
          id: "coverage",
          question: "Which states should be captured?",
          header: "Coverage",
          multiSelect: true,
          options: [
            { label: "Light theme", description: "Capture the default palette." },
            { label: "Component states", description: "Capture each named story." },
          ],
        },
      ],
    },
    response: {
      action: "accept",
      content: {
        renderer: "Pinned Chromium",
        coverage: ["Light theme", "Component states"],
      },
    },
  },
};

export const Approved: Story = {
  args: {
    message: "Claude wants to run the project tests.",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'Bash({"command":"pnpm test"})',
    status: "responded",
    response: { action: "accept" },
  },
};

export const ResolvedElsewhere: Story = {
  args: {
    message: "Claude wants to run the project tests.",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'Bash({"command":"pnpm test"})',
    status: "responded",
    response: { action: "auto_resolved" },
  },
};

export const PromptExpired: Story = {
  args: {
    message: "Claude wants to run the project tests.",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'Bash({"command":"pnpm test"})',
    status: "responded",
    response: { action: "auto_resolved", reason: "unanswered" },
  },
};

export const Cancelled: Story = {
  args: {
    message: "Claude wants to run the project tests.",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview: 'Bash({"command":"pnpm test"})',
    status: "responded",
    response: { action: "cancel" },
  },
};
