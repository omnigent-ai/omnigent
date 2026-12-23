// Guards the rule on which proposals an older server lists as waiting were replaced, which
// the proposals list leaves out for the chat card, the Mandate dialog and the counts.
import { describe, expect, it } from "vitest";
import type { MandateProposal } from "./factoryApi";
import { isReplacedProposal, partitionProposals } from "./mandateProposals";

// A numeric session id, as some deployments write them, not 32 hex.
const SESSION = "9007199254740993";

/** A waiting proposal from SESSION; *extra* adds what a server sends besides. */
function proposal(id: string, updatedAt: number, extra: object = {}): MandateProposal {
  return {
    id,
    text: `Proposal ${id}`,
    source_session_id: SESSION,
    updated_at: updatedAt,
    ...extra,
  };
}

describe("isReplacedProposal", () => {
  it.each([
    ["the server says so", proposal("a", 1, { replaced: true }), []],
    [
      "a newer one from its session waits, on a server that doesn't say",
      proposal("a", 1),
      [proposal("b", 2)],
    ],
    [
      "a newer one waits though the server says no, as when its mark didn't save",
      proposal("a", 1, { replaced: false }),
      [proposal("b", 2, { replaced: false })],
    ],
    ["an older server sends its stored mark", proposal("a", 1, { replaced_by: "b" }), []],
    [
      "an older server moved its row time past the newer one's",
      proposal("a", 5, { proposed_at: 1 }),
      [proposal("b", 2, { proposed_at: 2 })],
    ],
    [
      "a newer one was proposed later in the same second",
      proposal("a", 1, { proposed_ns: 1_000_000_000 }),
      [proposal("b", 1, { proposed_ns: 1_500_000_000 })],
    ],
  ])("reads replaced when %s", (_case, subject, others) => {
    expect(isReplacedProposal(subject, [subject, ...others])).toBe(true);
  });

  it.each([
    ["it's the newest", proposal("b", 2), [proposal("a", 1)]],
    [
      "the other was proposed in the same second, as far as anyone can tell",
      proposal("a", 1),
      [proposal("b", 1)],
    ],
    [
      "its row time moved past the newer one's",
      proposal("b", 2, { proposed_at: 2 }),
      [proposal("a", 5, { proposed_at: 1 })],
    ],
    [
      "only another session's newer one waits",
      proposal("a", 1),
      [{ ...proposal("b", 2), source_session_id: "another-session" }],
    ],
    [
      "people made both, with no session",
      { ...proposal("a", 1), source_session_id: null },
      [{ ...proposal("b", 2), source_session_id: null }],
    ],
  ])("reads current when %s", (_case, subject, others) => {
    expect(isReplacedProposal(subject, [subject, ...others])).toBe(false);
  });
});

describe("partitionProposals", () => {
  it("sets apart each session's earlier proposals, and none a person or no session made", () => {
    const noSession = (id: string, at: number) =>
      ({ ...proposal(id, at), source_session_id: undefined }) as unknown as MandateProposal;
    const listed = [
      // Unmarked, so only the newer one from its session shows it was replaced.
      proposal("a", 1),
      proposal("b", 2),
      { ...proposal("c", 1), source_session_id: null },
      { ...proposal("d", 1), source_session_id: "another-session" },
      // Without a session id at all, nothing groups them.
      noSession("e", 1),
      noSession("f", 2),
    ];
    const { waiting, replaced } = partitionProposals(listed);
    expect(waiting.map((item) => item.id)).toEqual(["b", "c", "d", "e", "f"]);
    expect(replaced.map((item) => item.id)).toEqual(["a"]);
  });
});
