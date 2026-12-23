// The shared project fields: default labels for Project settings, and inherit rows and locks for a Factory role.
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useAgentModelChoices } from "@/hooks/useAgentModelChoices";
import { ProjectAgentFields } from "./ProjectAgentFields";

const CLAUDE = {
  id: "ag_claude",
  name: "claude-native-ui",
  display_name: "Claude Code",
  harness: "claude-native",
  description: null,
  skills: [],
};
const NONE = "__none__";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("shared project agent fields", () => {
  it.each([false, true])(
    "keeps default behavior and supports role inheritance (role: %s)",
    async (role) => {
      const requests: string[] = [];
      vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
        requests.push(String(input));
        return Response.json({ name: "session agent", harness: null, data: [] });
      });
      function Fields() {
        const [agentId, setAgentId] = useState<string | null>(null);
        const [model, setModel] = useState(NONE);
        const [effort, setEffort] = useState(NONE);
        const [mode, setMode] = useState(NONE);
        const [locked, setLocked] = useState(false);
        const choices = useAgentModelChoices(CLAUDE, null, { poll: false });
        return (
          <>
            <ProjectAgentFields
              agentId={agentId}
              setAgentId={setAgentId}
              model={model}
              setModel={setModel}
              effort={effort}
              setEffort={setEffort}
              permissionMode={mode}
              setPermissionMode={setMode}
              agents={[
                CLAUDE,
                {
                  id: "ag_session",
                  name: "session agent",
                  display_name: "Session agent",
                  description: null,
                  harness: null,
                  skills: [],
                  sessionId: "session_unresolved",
                },
              ]}
              choices={choices}
              permissionHarness="claude-native"
              supportsProjectModes
              roleModes={{}}
              host={null}
              sandboxSelected={false}
              disabled={false}
              onDropdownOpenChange={() => {}}
              {...(role
                ? {
                    inheritLabels: {
                      agent: "Project default (Claude Code)",
                      model: "Project default (Sonnet)",
                      effort: "Project default (High)",
                      permissionMode: "Project default (Auto)",
                    },
                    permissionModeOptions: [
                      { value: NONE, label: "Project default" },
                      { value: "auto", label: "Auto" },
                    ],
                    agentDisabled: locked,
                    permissionModeDisabled: locked,
                    prefetchAgentDetails: false,
                  }
                : {})}
            />
            <button type="button" onClick={() => setLocked(true)}>
              Lock owner fields
            </button>
            <output data-testid="selection">
              {JSON.stringify({ agentId, model, effort, mode })}
            </output>
          </>
        );
      }
      render(
        <QueryClientProvider client={new QueryClient()}>
          <TooltipProvider>
            <Fields />
          </TooltipProvider>
        </QueryClientProvider>,
      );
      const agent = within(screen.getByTestId("project-settings-agent")).getByRole("button");
      expect(agent).toHaveTextContent(role ? "Project default (Claude Code)" : "No default");
      expect(screen.getByTestId("project-settings-model")).toHaveTextContent(
        role ? "Project default (Sonnet)" : "No default",
      );
      expect(screen.getByTestId("project-settings-effort")).toHaveTextContent(
        role ? "Project default (High)" : "No default",
      );
      const permission = screen.getByTestId("project-settings-permission-mode");
      expect(permission).toHaveTextContent(
        role ? "Project default (Auto)" : "Agent / harness default",
      );
      fireEvent.pointerDown(permission, { button: 0, pointerType: "mouse" });
      expect(Boolean(screen.queryByRole("option", { name: "Plan" }))).toBe(!role);
      expect(
        screen.getByRole("option", {
          name: role ? "Project default (Auto)" : "Agent / harness default",
        }),
      ).toBeInTheDocument();
      fireEvent.click(screen.getByRole("option", { name: "Auto" }));
      fireEvent.pointerDown(agent, { button: 0, pointerType: "mouse" });
      expect(
        Boolean(screen.queryByRole("menuitem", { name: "Project default (Claude Code)" })),
      ).toBe(role);
      fireEvent.click(screen.getByTestId("new-chat-landing-agent-ag_claude"));
      expect(agent).toHaveTextContent("Claude Code");
      expect(
        requests.filter((path) => path === "/v1/sessions/session_unresolved/agent"),
      ).toHaveLength(role ? 0 : 1);
      if (role) {
        expect(screen.queryByRole("button", { name: "Clear" })).toBeNull();
        fireEvent.pointerDown(agent, { button: 0, pointerType: "mouse" });
        fireEvent.click(screen.getByRole("menuitem", { name: "Project default (Claude Code)" }));
      } else fireEvent.click(screen.getByRole("button", { name: "Clear" }));
      expect(screen.getByTestId("selection")).toHaveTextContent(
        JSON.stringify({ agentId: null, model: NONE, effort: NONE, mode: NONE }),
      );
      if (role) {
        // Re-picking the inherited agent keeps the role's other choices.
        fireEvent.pointerDown(screen.getByTestId("project-settings-model"), {
          button: 0,
          pointerType: "mouse",
        });
        fireEvent.click(screen.getByRole("option", { name: "Opus" }));
        const picked = screen.getByTestId("selection").textContent ?? "";
        expect(picked).not.toContain(`"model":"${NONE}"`);
        fireEvent.pointerDown(agent, { button: 0, pointerType: "mouse" });
        fireEvent.click(screen.getByRole("menuitem", { name: "Project default (Claude Code)" }));
        expect(screen.getByTestId("selection")).toHaveTextContent(picked);
        fireEvent.click(screen.getByRole("button", { name: "Lock owner fields" }));
        expect(agent).toBeDisabled();
        expect(permission).toBeDisabled();
        expect(screen.getByTestId("project-settings-model")).toBeEnabled();
        expect(screen.getByTestId("project-settings-effort")).toBeEnabled();
      }
    },
  );
});
