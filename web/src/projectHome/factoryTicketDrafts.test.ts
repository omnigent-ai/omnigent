import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/sessionsApi";
import {
  clearFactoryDraftsForTests,
  dropDraftsOnRefusal,
  dropFactoryDrafts,
  useFactoryDraft,
} from "./factoryTicketDrafts";

const person = vi.hoisted(() => ({
  owner: "ann@example.com",
  known: true,
  listeners: new Set<() => void>(),
}));
vi.mock("@/lib/workspaceDraftOwner", () => ({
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
  clearFactoryDraftsForTests();
});

const stored = () => Object.keys(sessionStorage).filter((key) => key.includes("factory-tickets"));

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
    act(() => result.current[1]("   "));
    expect(stored()).toEqual([]);
  });

  it("saves a change made after the form closed, as a post that lands late does", () => {
    const { result, unmount } = renderHook(() =>
      useFactoryDraft("project-1", "ticket-1", "comment"),
    );
    act(() => result.current[1]("Posting this"));
    unmount();
    result.current[1]((current) => (current === "Posting this" ? "" : current));
    expect(stored()).toEqual([]);
  });

  it("drops only the viewer's drafts when they're refused a project", () => {
    const anns = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => anns.result.current[1]("Ann's draft"));
    person.owner = "sam@example.com";
    const sams = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => sams.result.current[1]("Sam's draft"));
    dropFactoryDrafts("project-1");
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
    dropDraftsOnRefusal(new ApiError("No", 403, null), "ann@example.com", "project-1");
    expect(
      renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment")).result.current[0],
    ).toBe("Sam's draft");
    // An expired sign-in keeps the drafts.
    dropDraftsOnRefusal(new ApiError("Expired", 401, null), "sam@example.com", "project-1");
    expect(stored()).toHaveLength(1);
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
      const { result } = renderHook(() => useFactoryDraft(projectId, ticketId, "comment"));
      act(() => result.current[1](`Draft for ${projectId}/${ticketId}`));
    };
    write("project-1", "ticket-1");
    write("project-1", "ticket-2");
    write("project-1", null);
    write("project-2", "ticket-1");
    dropFactoryDrafts("project-1", "ticket-1");
    expect(stored()).toHaveLength(3);
    dropFactoryDrafts("project-1");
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

  it("keeps text typed before sign-in is known in the form only, then moves it to the person", () => {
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

  it("doesn't move early text over a draft the person already has", () => {
    const anns = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => anns.result.current[1]("Ann's draft"));
    person.owner = "(signed out)";
    person.known = false;
    const { result } = renderHook(() => useFactoryDraft("project-1", "ticket-1", "comment"));
    act(() => result.current[1]("Typed early"));
    signInSettles("ann@example.com");
    expect(result.current[0]).toBe("Ann's draft");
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
