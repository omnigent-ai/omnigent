import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useOptionalInboxItems } from "@/hooks/useSidebarData";
import { showNotification } from "@/lib/browserNotifications";
import type { Suggestion } from "@/lib/proactiveInbox";
import { InboxQuestionNotifier, SessionQuestions } from "./SessionQuestions";

vi.mock("@/hooks/useSidebarData", async (importActual) => ({
  ...(await importActual<object>()),
  useOptionalInboxItems: vi.fn(),
}));
vi.mock("@/lib/browserNotifications", async (importActual) => ({
  ...(await importActual<object>()),
  showNotification: vi.fn(),
}));

type Inbox = NonNullable<ReturnType<typeof useOptionalInboxItems>>;

const question = (id: string, sourceSessionId = "sess_1") =>
  ({
    id,
    kind: "decision",
    title: `Question ${id}`,
    bodyMd: "The cart service needs a store.",
    media: [
      {
        type: "questions",
        questions: [
          {
            question: "Which database?",
            header: "Database",
            options: [{ label: "Redis" }, { label: "Postgres" }],
            recommended: null,
          },
        ],
      },
    ],
    sourceSessionId,
  }) as unknown as Suggestion;

function setInbox(items: Suggestion[], overrides: Partial<Inbox> = {}) {
  const inbox = { enabled: true, isLoading: false, items, answer: vi.fn(), ...overrides } as Inbox;
  vi.mocked(useOptionalInboxItems).mockReturnValue(inbox);
  return inbox;
}

beforeEach(() => vi.mocked(showNotification).mockClear());
afterEach(cleanup);

describe("SessionQuestions", () => {
  it("shows the session's own question and answers it in place", async () => {
    const inbox = setInbox([question("a"), question("b", "sess_2")]);
    render(<SessionQuestions sessionId="sess_1" />, { wrapper: MemoryRouter });
    expect(screen.queryByText("Question b")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Question a/ }));
    fireEvent.click(screen.getByLabelText("Postgres"));
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(inbox.answer).toHaveBeenCalledWith(inbox.items[0], {
        answers: { "Which database?": "Postgres" },
      }),
    );
  });

  it("takes no room in a session that asked nothing", () => {
    setInbox([question("b", "sess_2")]);
    const { container } = render(<SessionQuestions sessionId="sess_1" />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("InboxQuestionNotifier", () => {
  const show = (path = "/") => {
    const tree = () => (
      <MemoryRouter initialEntries={[path]}>
        <InboxQuestionNotifier />
      </MemoryRouter>
    );
    const { rerender } = render(tree());
    return (items: Suggestion[]) => act(() => (setInbox(items), rerender(tree())));
  };

  it("notifies once for a question that arrives, not for those already there", () => {
    setInbox([], { isLoading: true });
    const update = show();
    update([question("old")]);
    expect(showNotification).not.toHaveBeenCalled();
    update([question("new"), question("old")]);
    update([question("new"), question("old")]);
    expect(showNotification).toHaveBeenCalledTimes(1);
    expect(showNotification).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Question new", navigatePath: "/inbox" }),
    );
  });

  it.each(["/inbox", "/c/sess_1"])("stays quiet while the viewer looks at %s", (path) => {
    vi.spyOn(document, "hasFocus").mockReturnValue(true);
    setInbox([]);
    const update = show(path);
    update([question("new")]);
    expect(showNotification).not.toHaveBeenCalled();
    vi.mocked(document.hasFocus).mockReturnValue(false);
    update([question("later"), question("new")]);
    expect(showNotification).toHaveBeenCalledTimes(1);
  });
});
