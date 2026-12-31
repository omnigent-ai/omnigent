import {
  emptyTriggerFields,
  TRIGGER_SOURCES,
  TRIGGER_TEMPLATES,
  withTriggerEvent,
  type TriggerFields,
  type TriggerSource,
  type TriggerTemplate,
} from "./triggerTemplates";

interface AutomationTemplate extends TriggerTemplate {
  id: string;
  trigger: TriggerSource;
  prefill: { name: string; prompt: string };
  /** What the trigger form opens with, for a card that fills in more than its integration. */
  triggerFields?: TriggerFields;
  needs: string;
  testId: string;
}

function integrationTemplate(source: TriggerSource): AutomationTemplate {
  return {
    ...TRIGGER_TEMPLATES[source],
    id: source,
    trigger: source,
    prefill: { name: TRIGGER_TEMPLATES[source].name, prompt: "" },
    needs: `Requires ${TRIGGER_TEMPLATES[source].toolsExample}.`,
    testId: `suggestion-trigger-${source}`,
  };
}

const FIRST_PASS_REVIEW_INSTRUCTIONS = `Do a first review of this pull request for me. Don't post anything on GitHub until I answer.

1. Read the description, the diff and the comments already there. Check out the branch if you need to run something.
2. Look for bugs, missing tests, and anything that doesn't match the description. Confirm each finding in the code before you report it.
3. Ask me what to post, in my Inbox if you can, otherwise in this session. Link the pull request and give a two-sentence summary, the risk (low, medium or high), and each finding with its file and line. Offer to approve, approve with comments, ask for changes, or post nothing, and say which you would choose.
4. When I answer, check whether the pull request changed since your review. If it did, review the new commits and ask me again. Otherwise post what I chose as one review.`;

// Shared by the full gallery and the empty-state preview.
export const AUTOMATION_TEMPLATES: AutomationTemplate[] = [
  ...TRIGGER_SOURCES.map(integrationTemplate),
  {
    ...integrationTemplate("github"),
    id: "first-pass-review",
    title: "First-pass reviews",
    description:
      "When someone asks for your review, start a session that reviews the pull request and asks you what to post.",
    prefill: { name: "First-pass reviews", prompt: "" },
    triggerFields: {
      ...withTriggerEvent("github", emptyTriggerFields("github"), "review"),
      instructions: FIRST_PASS_REVIEW_INSTRUCTIONS,
    },
    testId: "suggestion-first-pass-review",
  },
];
