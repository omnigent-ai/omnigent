import { useMutation } from "@tanstack/react-query";
import { sendUserMessage } from "@/lib/sessionsApi";
import { useNavigate, useSearchParams } from "@/lib/routing";
import { projectOrchestratorPath, withoutProjectTool } from "./projectHomeNavigation";
import { useProjectRecord } from "./useProjectAgentSession";

/** What "Set up the team" sends the Lead; its project-setup skill runs the interview. */
export const LEAD_SETUP_REQUEST =
  "Set up this project for me. Ask me what you need to know, then show me the team, " +
  "mandate, stages and description you'd create, and wait for my go before creating anything.";

/** A staffing request in the person's own words, e.g. "someone to own deploys". */
export function leadHiringRequest(need: string): string {
  return `Help me staff this project: ${need.trim()}`;
}

/** Ways to start an empty Lead chat; each fills the composer to send or finish. */
export const LEAD_STARTERS: readonly { label: string; text: string }[] = [
  { label: "Set up this project", text: LEAD_SETUP_REQUEST },
  { label: "Hire a team for…", text: "Hire a team for " },
];

/**
 * Sends the project's Lead a message, then opens the Lead's chat beside the board.
 * `available` is false while the project loads or when the owner removed the Lead.
 */
export function useAskLead(projectId: string | null) {
  const navigate = useNavigate();
  const [search] = useSearchParams();
  const project = useProjectRecord(projectId).data;
  const leadSessionId = project?.lead_removed ? null : (project?.main_session_id ?? null);
  const ask = useMutation({
    mutationFn: async (text: string) => {
      if (leadSessionId === null) throw new Error("The Lead isn't available right now.");
      const sent = await sendUserMessage(leadSessionId, text);
      if (sent.denied) throw new Error("You can't message this project's Lead.");
    },
    onSuccess: () => {
      if (projectId) navigate(projectOrchestratorPath(projectId, withoutProjectTool(search)));
    },
  });
  return {
    available: leadSessionId !== null,
    /** Setting up the team is the owner's call, so only the owner sees the setup prompts. */
    owner: project !== undefined && project.shared !== true,
    ask,
  };
}
