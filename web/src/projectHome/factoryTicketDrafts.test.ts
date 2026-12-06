import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/sessionsApi";
import {
  clearFactoryDraftsForTests,
  clearSentFactoryDrafts,
  dropDraftsOnRefusal,
  dropFactoryDrafts,
  factoryDraftSender,
  useFactoryDraft,
  useFactoryDraftValue,
  type FactoryDraftField,
} from "./factoryTicketDrafts";

const person = vi.hoisted(() => ({
  owner: "ann@example.com",
  known: true,
  listeners: new Set<() => void>(),
}));
vi.mock("@/lib/workspaceDraftOwner", () => ({
  SIGNED_OUT_DRAFT_OWNER: "(signed out)",
  useWorkspaceDraftOwner: () => person.owner,
  draftOwner: () => person.owner,
}));
vi.mock("@/lib/identity", () => ({
  getIdentityStatus: () =>
    person.known ? { kind: "signedIn", userId: person.owner } : { kind: "unknown" },
  subscribeIdentity: (listener: () => void) => {
    person.listeners.add(listener);
    return () => person.listeners.delete(listener);
  },
}));

/** The server says who's signed in, as `resolveIdentity` tells its listeners. */
function signInSettles(owner: string) {
  person.owner = owner;
  person.known = true;
  act(() => person.listeners.forEach((listener) => listener()));
}

afterEach(() => {
  person.owner = "ann@example.com";
  person.known = true;
  person.listeners.clear();
  vi.restoreAllMocks();
  clearFactoryDraftsForTests();
});

const stored = () => Object.keys(sessionStorage).filter((key) => key.includes("factory-tickets"));
/** The stored drafts' text, read from storage itself, since a form opening can move early text. */
const storedText = () =>
  stored().map(
    (key) => (JSON.parse(sessionStorage.getItem(key) ?? "{}") as { value?: string }).value,
  );
/** Who made a read, as a request captures it once sign-in is known. */
const signedIn = (owner: string) => ({ owner, known: true });

describe("Factory ticket drafts", () => {
  it("keeps a draft per project, ticket and field for this window, and drops it when blank", () => {
    const { result, rerender } = renderHook(
      ({ ticketId }) => useFactoryDraft("project-1", ticketId, "comment"),
      { initialProps: { ticketId: "ticket-1" as string | null } },
    );
    act(() => result.current[1]("Half a thought"));
    expect(result.current[0]).toBe("Half a thought");
    // Another ticket starts empty; coming back restores the draft.
    rerender({ ticketId: "ticket-2" });
    expect(result.current[0]).toBe("");
    rerender({ ticketId: "ticket-1" });
    expect(result.current[0]).toBe("Half a thought");
    // A reload of the window reads it back; nothing goes to storage that outlives the window.
    const reloaded = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    expect(reloaded.result.current[0]).toBe("Half a thought");
    expect(Object.keys(localStorage)).toEqual([]);
    // Two forms open on the same draft each show the other's edits at once.
    act(() => reloaded.result.current[1]("Half a thought, and more"));
    expect(result.current[0]).toBe("Half a thought, and more");
    act(() => result.current[1]("Half a thought, and more."));
    expect(reloaded.result.current[0]).toBe("Half a thought, and more.");
    // Blank text stays in the form but isn't kept.
    act(() => result.current[1]("   "));
    expect(result.current[0]).toBe("   ");
    expect(stored()).toEqual([]);
  });

  it("keeps text in the form when this window can't store it", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Full", "QuotaExceededError");
    });
    const { result } = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => result.current[1]("Not stored"));
    expect(result.current[0]).toBe("Not stored");
    expect(stored()).toEqual([]);
  });

  it("applies a closed form's late change to the draft as it stands, keeping a newer form's edits", () => {
    const draft = () => renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    const posted = (current: string) => (current === "Posting this" ? "" : current);
    const closed = draft();
    act(() => closed.result.current[1]("Posting this"));
    closed.unmount();
    closed.result.current[1](posted);
    expect(stored()).toEqual([]);
    // Edits made in a form opened while the post was pending outlast it.
    const first = draft();
    act(() => first.result.current[1]("Posting this"));
    first.unmount();
    const reopened = draft();
    expect(reopened.result.current[0]).toBe("Posting this");
    act(() => reopened.result.current[1]("Posting this, and more"));
    act(() => first.result.current[1](posted));
    expect(reopened.result.current[0]).toBe("Posting this, and more");
    reopened.unmount();
    expect(draft().result.current[0]).toBe("Posting this, and more");
  });

  it("clears what a form sent, once sent, only while every field still holds it", () => {
    const title = renderHook(() => useFactoryDraft("project-1", null, "title"));
    const description = renderHook(() => useFactoryDraft("project-1", null, "description"));
    act(() => {
      title.result.current[1]("Add an audit log");
      description.result.current[1]("Who changed what");
    });
    const sent = { title: "Add an audit log", description: "Who changed what" };
    const sender = factoryDraftSender();
    act(() => description.result.current[1]("Who changed what, and when"));
    act(() => clearSentFactoryDrafts("project-1", null, sent, sender));
    expect(title.result.current[0]).toBe("Add an audit log");
    expect(stored()).toHaveLength(2);
    // A description is sent as written, so a new line at its end is a change.
    act(() => description.result.current[1]("Who changed what\n"));
    act(() => clearSentFactoryDrafts("project-1", null, sent, sender));
    expect(stored()).toHaveLength(2);
    act(() => description.result.current[1]("Who changed what"));
    // A title is sent trimmed, so space added around it isn't.
    act(() => title.result.current[1]("Add an audit log "));
    act(() => clearSentFactoryDrafts("project-1", null, sent, sender));
    expect(title.result.current[0]).toBe("");
    expect(description.result.current[0]).toBe("");
    expect(stored()).toEqual([]);
  });

  it("clears the drafts of whoever sent them, even once someone else is signed in", () => {
    const anns = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => anns.result.current[1]("Done"));
    const ann = factoryDraftSender();
    person.owner = "sam@example.com";
    const sams = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => sams.result.current[1]("Done"));
    act(() => clearSentFactoryDrafts("project-1", "ticket-1", { comment: "Done" }, ann));
    expect(sams.result.current[0]).toBe("Done");
    expect(stored()).toHaveLength(1);
    person.owner = "ann@example.com";
    expect(
      renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment")).result.current[0],
    ).toBe("");
  });

  it("clears text sent before sign-in was known from the person it moved to", () => {
    person.owner = "(signed out)";
    person.known = false;
    const { result } = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => result.current[1]("Typed early"));
    const early = factoryDraftSender();
    signInSettles("ann@example.com");
    expect(stored()).toHaveLength(1);
    act(() => clearSentFactoryDrafts("project-1", "ticket-1", { comment: "Typed early" }, early));
    expect(result.current[0]).toBe("");
    expect(stored()).toEqual([]);
  });

  it("leaves the saved draft once early text added to it is sent", () => {
    const anns = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => anns.result.current[1]("Ann's draft"));
    person.owner = "(signed out)";
    person.known = false;
    const { result } = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => result.current[1]("LGTM"));
    // Posted before sign-in settled; it settles before the post lands.
    const early = factoryDraftSender();
    signInSettles("ann@example.com");
    expect(result.current[0]).toBe("Ann's draft\n\nLGTM");
    act(() => clearSentFactoryDrafts("project-1", "ticket-1", { comment: "LGTM" }, early));
    expect(result.current[0]).toBe("Ann's draft");
    expect(stored()).toHaveLength(1);
  });

  it("clears what a known person sent while their sign-in was unchecked, even once someone else signs in", () => {
    const anns = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => anns.result.current[1]("Ann's draft"));
    // identity.ts never unsettles a known person today; this guards that it stays theirs if so.
    person.known = false;
    const typing = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => typing.result.current[1]("Sent unchecked"));
    const ann = factoryDraftSender();
    signInSettles("sam@example.com");
    act(() => clearSentFactoryDrafts("project-1", "ticket-1", { comment: "Sent unchecked" }, ann));
    // Ann's text was sent, so it doesn't join her saved draft when she's back.
    signInSettles("ann@example.com");
    typing.rerender();
    expect(typing.result.current[0]).toBe("Ann's draft");
  });

  it("leaves a saved new ticket once a title typed before sign-in settled is filed", () => {
    const title = () => renderHook(() => useFactoryDraft("project-1", null, "title")).result;
    const description = () =>
      renderHook(() => useFactoryDraft("project-1", null, "description")).result;
    const saved = { title: title(), description: description() };
    act(() => {
      saved.title.current[1]("Audit log");
      saved.description.current[1]("Who changed what");
    });
    person.owner = "(signed out)";
    person.known = false;
    const early = { title: title(), description: description() };
    act(() => early.title.current[1]("Fix login"));
    // Filed with the description left blank; sign-in settles before the filing lands.
    const sender = factoryDraftSender();
    signInSettles("ann@example.com");
    expect(early.title.current[0]).toBe("Audit log Fix login");
    act(() =>
      clearSentFactoryDrafts("project-1", null, { title: "Fix login", description: "" }, sender),
    );
    expect(early.title.current[0]).toBe("Audit log");
    expect(early.description.current[0]).toBe("Who changed what");
  });

  it("drops the signed-in person's drafts when a read started before sign-in settled is refused", () => {
    const anns = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => anns.result.current[1]("Ann's draft"));
    // The window reloads, and the read starts before the server has said who's signed in.
    person.owner = "(signed out)";
    person.known = false;
    const reader = factoryDraftSender();
    signInSettles("ann@example.com");
    act(() => dropDraftsOnRefusal(new ApiError("Gone", 404, null), reader, "project-1"));
    expect(stored()).toEqual([]);
  });

  it("drops them once sign-in settles when the refusal comes first, and keeps them on a 401", () => {
    const draft = (projectId: string, ticketId = "ticket-1") => {
      const { result, unmount } = renderHook(() => useFactoryDraft(projectId, ticketId, "comment"));
      act(() => result.current[1](`Ann's ${projectId}/${ticketId} draft`));
      unmount();
    };
    draft("project-1");
    draft("project-1", "ticket-2");
    draft("project-2");
    person.owner = "(signed out)";
    person.known = false;
    const reader = factoryDraftSender();
    act(() =>
      dropDraftsOnRefusal(new ApiError("Expired", 401, null), reader, "project-2", "ticket-1"),
    );
    act(() => dropDraftsOnRefusal(new ApiError("No", 403, null), reader, "project-1", "ticket-1"));
    // Until the server says who this is, nobody's drafts are known to be refused.
    expect(stored()).toHaveLength(3);
    signInSettles("ann@example.com");
    expect(stored()).toHaveLength(2);
    // Only the refused ticket's draft went; another ticket and the 401's project keep theirs.
    const kept = (projectId: string, ticketId: string) =>
      renderHook(() => useFactoryDraft(projectId, ticketId, "comment")).result.current[0];
    expect(kept("project-1", "ticket-2")).toBe("Ann's project-1/ticket-2 draft");
    expect(kept("project-2", "ticket-1")).toBe("Ann's project-2/ticket-1 draft");
  });

  it("drops only the drafts of a known person whose read was refused while their sign-in was unchecked", () => {
    const anns = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => anns.result.current[1]("Ann's draft"));
    // identity.ts never unsettles a known person today; this guards that it stays theirs if so.
    person.known = false;
    const ann = factoryDraftSender();
    signInSettles("sam@example.com");
    const sams = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => sams.result.current[1]("Sam's draft"));
    act(() => dropDraftsOnRefusal(new ApiError("No", 403, null), ann, "project-1"));
    expect(sams.result.current[0]).toBe("Sam's draft");
    expect(stored()).toHaveLength(1);
  });

  it("drops only the viewer's drafts when they're refused a project", () => {
    const anns = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => anns.result.current[1]("Ann's draft"));
    person.owner = "sam@example.com";
    const sams = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => sams.result.current[1]("Sam's draft"));
    act(() => dropFactoryDrafts("project-1"));
    expect(stored()).toHaveLength(1);
    person.owner = "ann@example.com";
    expect(
      renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment")).result.current[0],
    ).toBe("Ann's draft");
  });

  it("drops the drafts of whoever was refused, even once someone else is signed in", () => {
    const anns = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => anns.result.current[1]("Ann's draft"));
    person.owner = "sam@example.com";
    const sams = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => sams.result.current[1]("Sam's draft"));
    // Ann's read was refused after Sam signed in in this window.
    act(() =>
      dropDraftsOnRefusal(new ApiError("No", 403, null), signedIn("ann@example.com"), "project-1"),
    );
    expect(
      renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment")).result.current[0],
    ).toBe("Sam's draft");
    // An expired sign-in keeps the drafts; a project that's gone drops them.
    act(() =>
      dropDraftsOnRefusal(
        new ApiError("Expired", 401, null),
        signedIn("sam@example.com"),
        "project-1",
      ),
    );
    expect(stored()).toHaveLength(1);
    act(() =>
      dropDraftsOnRefusal(
        new ApiError("Not found", 404, null),
        signedIn("sam@example.com"),
        "project-1",
      ),
    );
    expect(stored()).toEqual([]);
  });

  it("doesn't let a queued save of moved text undo a newer edit", () => {
    person.owner = "(signed out)";
    person.known = false;
    const { result } = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => result.current[1]("Typed early"));
    // Sign-in settles and the person posts in the same moment, before effects run.
    act(() => {
      signInSettles("ann@example.com");
      result.current[1]("");
    });
    expect(result.current[0]).toBe("");
    expect(stored()).toEqual([]);
  });

  it("lands an update made just before sign-in settled on the person's draft", () => {
    person.owner = "(signed out)";
    person.known = false;
    const { result } = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => result.current[1]("Hello"));
    // A post's success handler kept the update from before sign-in settled.
    const beforeSignIn = result.current[1];
    signInSettles("ann@example.com");
    expect(stored()).toHaveLength(1);
    act(() => beforeSignIn((current) => (current === "Hello" ? "" : current)));
    expect(result.current[0]).toBe("");
    expect(stored()).toEqual([]);
  });

  it("keeps the new-ticket form's fields apart from a ticket's comment", () => {
    const title = renderHook(() => useFactoryDraft("project-1", null, "title"));
    const comment = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => title.result.current[1]("Add an audit log"));
    act(() => comment.result.current[1]((current) => `${current}Thanks`));
    expect(title.result.current[0]).toBe("Add an audit log");
    expect(comment.result.current[0]).toBe("Thanks");
    expect(stored()).toHaveLength(2);
  });

  it("drops a ticket's or a whole project's drafts once the viewer is refused them", () => {
    const write = (projectId: string, ticketId: string | null) => {
      const { result, unmount } = renderHook(() => useFactoryDraft(projectId, ticketId, "comment"));
      act(() => result.current[1](`Draft for ${projectId}/${ticketId}`));
      unmount();
      return result.current[1];
    };
    const ticket1 = write("project-1", "ticket-1");
    write("project-1", "ticket-2");
    const newTicket = write("project-1", null);
    write("project-2", "ticket-1");
    act(() => dropFactoryDrafts("project-1", "ticket-1"));
    expect(stored()).toHaveLength(3);
    // A post that lands after the drop, keeping text it wasn't sent with, doesn't bring it back.
    act(() => ticket1((current) => current || "Typed while posting"));
    act(() => ticket1("Typed while posting"));
    expect(stored()).toHaveLength(3);
    act(() => dropFactoryDrafts("project-1"));
    act(() => newTicket("Typed while filing"));
    expect(stored()).toHaveLength(1);
    expect(
      renderHook(() => useFactoryDraft("project-2", "ticket-1", "comment")).result.current[0],
    ).toBe("Draft for project-2/ticket-1");
  });

  it("never shows one person's draft to another", () => {
    const sams = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    person.owner = "sam@example.com";
    sams.rerender();
    act(() => sams.result.current[1]("Sam's draft"));
    person.owner = "ann@example.com";
    sams.rerender();
    expect(sams.result.current[0]).toBe("");
    expect(
      renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment")).result.current[0],
    ).toBe("");
  });

  it("keeps text typed before sign-in is known out of storage, then moves it to the person", () => {
    person.owner = "(signed out)";
    person.known = false;
    const { result } = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => result.current[1]("Typed early"));
    // Nothing is kept under the stand-in owner, so it can't reach whoever signs in next.
    expect(stored()).toEqual([]);
    signInSettles("ann@example.com");
    expect(result.current[0]).toBe("Typed early");
    expect(stored()).toHaveLength(1);
    expect(
      renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment")).result.current[0],
    ).toBe("Typed early");
  });

  it("stores early text for the person once sign-in settles, even after every form closed", () => {
    person.owner = "(signed out)";
    person.known = false;
    const { result, unmount } = renderHook(() =>
      useFactoryDraft("project-1", "ticket-1", "comment"),
    );
    act(() => result.current[1]("Typed early"));
    // The person leaves Factory before the server says who they are.
    unmount();
    expect(stored()).toEqual([]);
    signInSettles("ann@example.com");
    // Stored before any form opens again, so a reload now keeps it.
    expect(stored()).toHaveLength(1);
    // With nothing left to store, it stops listening for sign-in.
    expect(person.listeners.size).toBe(0);
    expect(
      renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment")).result.current[0],
    ).toBe("Typed early");
  });

  it("listens for sign-in while any early text is left, and stops once the last is cleared or dropped", () => {
    person.owner = "(signed out)";
    person.known = false;
    const first = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    const second = renderHook(() => useFactoryDraft("project-1", "ticket-2", "comment"));
    act(() => {
      first.result.current[1]("One");
      second.result.current[1]("Two");
    });
    first.unmount();
    second.unmount();
    expect(person.listeners.size).toBe(1);
    // A post that lands late clears one; the other still waits for sign-in.
    act(() => first.result.current[1](""));
    expect(person.listeners.size).toBe(1);
    // Clearing the last lets go.
    act(() => second.result.current[1](""));
    expect(person.listeners.size).toBe(0);
    // So does dropping it.
    act(() => second.result.current[1]("Three"));
    expect(person.listeners.size).toBe(1);
    act(() => dropFactoryDrafts("project-1", "ticket-2", "(signed out)"));
    expect(person.listeners.size).toBe(0);
  });

  it("adds early text after a draft the person already has, so neither is lost", () => {
    const draft = (ticketId: string | null, field: FactoryDraftField) =>
      renderHook(() => useFactoryDraft("project-1", ticketId, field)).result;
    const saved = { comment: draft("ticket-1", "comment"), title: draft(null, "title") };
    const unchanged = draft(null, "description");
    const longer = draft("ticket-2", "comment");
    act(() => {
      saved.comment.current[1]("Ann's draft");
      saved.title.current[1]("Audit log");
      unchanged.current[1]("Who changed what");
      longer.current[1]("Please investigate this today");
    });
    person.owner = "(signed out)";
    person.known = false;
    const early = {
      comment: draft("ticket-1", "comment"),
      title: draft(null, "title"),
      description: draft(null, "description"),
      part: draft("ticket-2", "comment"),
    };
    act(() => {
      early.comment.current[1]("Typed early");
      early.title.current[1]("for admins");
      // The saved draft's own text isn't added twice, but text that's only part of it is kept.
      early.description.current[1]("Who changed what");
      early.part.current[1]("investigate");
    });
    signInSettles("ann@example.com");
    expect(early.comment.current[0]).toBe("Ann's draft\n\nTyped early");
    expect(early.title.current[0]).toBe("Audit log for admins");
    expect(early.description.current[0]).toBe("Who changed what");
    expect(early.part.current[0]).toBe("Please investigate this today\n\ninvestigate");
    expect(stored()).toHaveLength(4);
    // Sign-in settling again adds nothing twice.
    signInSettles("ann@example.com");
    expect(early.comment.current[0]).toBe("Ann's draft\n\nTyped early");
  });

  it("takes the newest early value for a field that holds one, such as a link, instead of joining", () => {
    const link = "pullRequestUrl";
    const saved = renderHook(() => useFactoryDraft("project-1", "ticket-1", link));
    act(() => saved.result.current[1]("https://github.example.com/org/repo/pull/1"));
    person.owner = "(signed out)";
    person.known = false;
    const early = renderHook(() => useFactoryDraft("project-1", "ticket-1", link));
    act(() => early.result.current[1]("https://github.example.com/org/repo/pull/2"));
    signInSettles("ann@example.com");
    expect(early.result.current[0]).toBe("https://github.example.com/org/repo/pull/2");
    expect(stored()).toHaveLength(1);
  });

  it("keeps text typed while a known person's sign-in couldn't be checked for that person alone", () => {
    const anns = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => anns.result.current[1]("Ann's draft"));
    // identity.ts never unsettles a known person today; this guards that it stays theirs if so.
    person.known = false;
    const typing = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => typing.result.current[1]("Typed while unchecked"));
    signInSettles("sam@example.com");
    expect(typing.result.current[0]).toBe("");
    expect(stored()).toHaveLength(1);
    // Ann signs in again, and the owner change is heard.
    signInSettles("ann@example.com");
    typing.rerender();
    expect(typing.result.current[0]).toBe("Ann's draft\n\nTyped while unchecked");
  });

  it("stores a known person's unchecked text for them once they're back, even with every form closed", () => {
    const anns = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => anns.result.current[1]("Ann's draft"));
    anns.unmount();
    // identity.ts never unsettles a known person today; this guards that it stays theirs if so.
    person.known = false;
    const typing = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => typing.result.current[1]("Typed while unchecked"));
    typing.unmount();
    signInSettles("sam@example.com");
    expect(storedText()).toEqual(["Ann's draft"]);
    signInSettles("ann@example.com");
    expect(storedText()).toEqual(["Ann's draft\n\nTyped while unchecked"]);
  });

  it("drops text typed before sign-in was known along with a refused project's drafts", () => {
    person.owner = "(signed out)";
    person.known = false;
    const early = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => early.result.current[1]("Typed early"));
    early.unmount();
    signInSettles("ann@example.com");
    // The person's read is refused before any form moves the early text to them.
    act(() => dropFactoryDrafts("project-1", undefined, "ann@example.com"));
    const { result } = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    expect(result.current[0]).toBe("");
    expect(stored()).toEqual([]);
  });

  it("keeps early text once a single-user server answers, though the owner stays the same", () => {
    person.owner = "(signed out)";
    person.known = false;
    const { result } = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => result.current[1]("Typed early"));
    expect(stored()).toEqual([]);
    signInSettles("(signed out)");
    expect(stored()).toHaveLength(1);
    expect(
      renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment")).result.current[0],
    ).toBe("Typed early");
  });
});

describe("Factory ticket drafts that tell none from cleared", () => {
  const value = (field: FactoryDraftField = "description") =>
    renderHook(() => useFactoryDraftValue("project-1", "ticket-1", field)).result;

  it("tells a draft cleared on purpose from no draft, across a reload, and keeps blanks as written", () => {
    const editor = value();
    expect(editor.current[0]).toBeNull();
    act(() => editor.current[1](""));
    expect(editor.current[0]).toBe("");
    // A reload reads it back as cleared, not missing.
    expect(value().current[0]).toBe("");
    expect(stored()).toHaveLength(1);
    // The plain hook shows it as blank.
    expect(
      renderHook(() => useFactoryDraft("project-1", "ticket-1", "description")).result.current[0],
    ).toBe("");
    act(() => editor.current[1]("  "));
    expect(value().current[0]).toBe("  ");
    expect(stored()).toHaveLength(1);
    // Written through the plain hook, blank text is shown but no longer kept.
    const plain = renderHook(() => useFactoryDraft("project-1", "ticket-1", "description"));
    act(() => plain.result.current[1]("  "));
    expect(plain.result.current[0]).toBe("  ");
    expect(stored()).toEqual([]);
    // And written as a value again, it's kept again.
    act(() => editor.current[1]("  "));
    expect(stored()).toHaveLength(1);
    act(() => editor.current[1](null));
    expect(editor.current[0]).toBeNull();
    expect(stored()).toEqual([]);
  });

  it("keeps a value storage refuses in the form, without a stale copy coming back on reload", () => {
    const editor = value();
    act(() => editor.current[1]("First version"));
    expect(stored()).toHaveLength(1);
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Full", "QuotaExceededError");
    });
    act(() => editor.current[1]("A long pasted log"));
    expect(editor.current[0]).toBe("A long pasted log");
    // The older copy is gone, so a reload can't show it as the current draft.
    expect(stored()).toEqual([]);
  });

  it("stops keeping a blank the plain hook writes over one kept before sign-in", () => {
    person.owner = "(signed out)";
    person.known = false;
    const editor = value();
    act(() => editor.current[1]("  "));
    const plain = renderHook(() => useFactoryDraft("project-1", "ticket-1", "description"));
    act(() => plain.result.current[1]("  "));
    signInSettles("ann@example.com");
    // Written last through the plain hook, the blank is shown but not kept.
    expect(stored()).toEqual([]);
  });

  it("leaves a cleared field as it is when a blank sent before sign-in settled doesn't match it", () => {
    const editor = value();
    act(() => editor.current[1](""));
    person.owner = "(signed out)";
    person.known = false;
    const sender = factoryDraftSender();
    signInSettles("ann@example.com");
    act(() => clearSentFactoryDrafts("project-1", "ticket-1", { description: "  " }, sender));
    expect(value().current[0]).toBe("");
    expect(stored()).toHaveLength(1);
  });

  it("clears what an edit saved back to no draft, a cleared field included", () => {
    const title = value("title");
    const description = value();
    act(() => {
      title.current[1]("Fix the login loop");
      description.current[1]("");
    });
    const sender = factoryDraftSender();
    act(() =>
      clearSentFactoryDrafts(
        "project-1",
        "ticket-1",
        { title: "Fix the login loop", description: "" },
        sender,
      ),
    );
    expect(title.current[0]).toBeNull();
    expect(description.current[0]).toBeNull();
    expect(stored()).toEqual([]);
  });

  it("keeps a draft cleared before sign-in settled, but never over a saved one", () => {
    const saved = renderHook(() => useFactoryDraft("project-1", "ticket-2", "description"));
    act(() => saved.result.current[1]("Saved text"));
    person.owner = "(signed out)";
    person.known = false;
    const cleared = value();
    const overSaved = renderHook(() =>
      useFactoryDraftValue("project-1", "ticket-2", "description"),
    ).result;
    act(() => {
      cleared.current[1]("");
      overSaved.current[1]("");
    });
    expect(cleared.current[0]).toBe("");
    expect(stored()).toHaveLength(1);
    signInSettles("ann@example.com");
    expect(value().current[0]).toBe("");
    expect(
      renderHook(() => useFactoryDraftValue("project-1", "ticket-2", "description")).result
        .current[0],
    ).toBe("Saved text");
    expect(stored()).toHaveLength(2);
  });

  it("lets a value written before sign-in settled replace the saved one, instead of joining it", () => {
    const saved = value("title");
    act(() => saved.current[1]("Fix login loop"));
    person.owner = "(signed out)";
    person.known = false;
    const editor = value("title");
    act(() => editor.current[1]("Fix login"));
    signInSettles("ann@example.com");
    expect(value("title").current[0]).toBe("Fix login");
    expect(stored()).toHaveLength(1);
  });

  it("drops the saved link or edit an early one replaced, once it's sent before sign-in settles", () => {
    const forms = () => ({
      link: renderHook(() => useFactoryDraft("project-1", "ticket-1", "pullRequestUrl")),
      title: renderHook(() => useFactoryDraftValue("project-1", "ticket-1", "title")),
      description: renderHook(() => useFactoryDraftValue("project-1", "ticket-1", "description")),
      comment: renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment")),
    });
    const close = (open: ReturnType<typeof forms>) => {
      for (const form of Object.values(open)) form.unmount();
    };
    const saved = forms();
    act(() => {
      saved.link.result.current[1]("https://github.example.com/org/repo/pull/1");
      saved.title.result.current[1]("Fix login loop");
      saved.description.result.current[1]("Who changed what");
      saved.comment.result.current[1]("Ann's draft");
    });
    close(saved);
    person.owner = "(signed out)";
    person.known = false;
    const pullRequestUrl = "https://github.example.com/org/repo/pull/2";
    const early = forms();
    act(() => {
      early.link.result.current[1](pullRequestUrl);
      early.title.result.current[1]("Fix login");
      // Cleared on purpose in the editor, so the saved description goes once that's sent.
      early.description.result.current[1]("");
      early.comment.result.current[1]("LGTM");
    });
    close(early);
    // Each lands before sign-in settles, with every form closed.
    const sender = factoryDraftSender();
    act(() => {
      clearSentFactoryDrafts("project-1", "ticket-1", { pullRequestUrl }, sender);
      clearSentFactoryDrafts("project-1", "ticket-1", { title: "Fix login" }, sender);
      clearSentFactoryDrafts("project-1", "ticket-1", { description: "" }, sender);
      clearSentFactoryDrafts("project-1", "ticket-1", { comment: "LGTM" }, sender);
    });
    // Text typed since, then erased or discarded, doesn't bring them back.
    const again = forms();
    act(() => {
      again.link.result.current[1]("https://github.example.com/org/repo/pull/3");
      again.title.result.current[1]("Fix login again");
    });
    act(() => {
      again.link.result.current[1]("");
      again.title.result.current[1](null);
    });
    close(again);
    signInSettles("ann@example.com");
    // The link and edits they replaced go; a sent comment never replaced the saved one.
    expect(storedText()).toEqual(["Ann's draft"]);
    expect(person.listeners.size).toBe(0);
  });

  it("keeps a draft written after an early link or edit was sent, even the saved one again", () => {
    const link = (ticketId: string) =>
      renderHook(() => useFactoryDraft("project-1", ticketId, "pullRequestUrl"));
    const editor = () =>
      renderHook(() => useFactoryDraftValue("project-1", "ticket-3", "description"));
    const pull = (number: number) => `https://github.example.com/org/repo/pull/${number}`;
    const anns = { open: link("ticket-1"), closed: link("ticket-2"), editor: editor() };
    act(() => {
      anns.open.result.current[1](pull(1));
      anns.closed.result.current[1](pull(1));
      anns.editor.result.current[1]("Who changed what");
    });
    anns.closed.unmount();
    anns.editor.unmount();
    // identity.ts never unsettles a known person today; this guards that a newer draft stays if so.
    person.known = false;
    const sender = factoryDraftSender();
    for (const ticketId of ["ticket-1", "ticket-2"]) {
      const early = link(ticketId);
      act(() => early.result.current[1](pull(2)));
      act(() => clearSentFactoryDrafts("project-1", ticketId, { pullRequestUrl: pull(2) }, sender));
    }
    const earlyEditor = editor();
    act(() => earlyEditor.result.current[1]("Who changed"));
    act(() =>
      clearSentFactoryDrafts("project-1", "ticket-3", { description: "Who changed" }, sender),
    );
    // Before sign-in settles, an open form writes a newer link; closed ones, the saved link
    // again and a description cleared on purpose.
    act(() => {
      anns.open.result.current[1](pull(3));
      anns.closed.result.current[1](pull(1));
      anns.editor.result.current[1]("");
    });
    signInSettles("ann@example.com");
    expect(storedText().sort()).toEqual(["", pull(1), pull(3)]);
  });

  it("drops a cleared draft with the rest when the viewer is refused the ticket", () => {
    const { result, unmount } = renderHook(() =>
      useFactoryDraftValue("project-1", "ticket-1", "description"),
    );
    act(() => result.current[1](""));
    unmount();
    act(() =>
      dropDraftsOnRefusal(new ApiError("No", 403, null), signedIn(person.owner), "project-1"),
    );
    expect(stored()).toEqual([]);
    // A setter kept from before the drop can't bring it back.
    act(() => result.current[1]("Written late"));
    expect(value().current[0]).toBeNull();
    expect(stored()).toEqual([]);
  });

  it("stores a field cleared before sign-in once it settles, with every form closed, then stops listening", () => {
    person.owner = "(signed out)";
    person.known = false;
    const { result, unmount } = renderHook(() =>
      useFactoryDraftValue("project-1", "ticket-1", "description"),
    );
    act(() => result.current[1](""));
    unmount();
    expect(person.listeners.size).toBe(1);
    signInSettles("ann@example.com");
    expect(storedText()).toEqual([""]);
    expect(person.listeners.size).toBe(0);
  });
});
