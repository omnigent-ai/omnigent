import { cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/sessionsApi";
import type { OttoPersonAction } from "./ottoChat";
import { runOttoPersonAction } from "./ottoApi";
import type * as OttoApiModule from "./ottoApi";
import { OttoPersonActionView } from "./OttoPersonAction";
import { PERSON_ACTIONS_STORAGE_KEY, markPersonActionDone } from "./ottoPersonActionStore";
import { renderWithOtto } from "./testUtils";

vi.mock("./ottoApi", async (importOriginal) => ({
  ...(await importOriginal<typeof OttoApiModule>()),
  runOttoPersonAction: vi.fn(),
}));

const project = { id: "p1", name: "web-app", board: "board" } as const;
const ticket = { id: "t1", title: "Pick a base branch", number: 14 };
const reply: OttoPersonAction = {
  action: "post_comment",
  project,
  ticket,
  text: "Go with main.",
};
const signOff: OttoPersonAction = { action: "sign_off", project, ticket, label: "risk-ok" };
const factoryOn: OttoPersonAction = { action: "factory_on", project };

describe('Otto\'s "you do it" buttons', () => {
  beforeEach(() => {
    window.localStorage.removeItem(PERSON_ACTIONS_STORAGE_KEY);
    vi.mocked(runOttoPersonAction).mockReset().mockResolvedValue();
  });
  afterEach(cleanup);

  it("posts Otto's draft as the person, after they edit it", async () => {
    renderWithOtto(<OttoPersonActionView cardId="c1" action={reply} />);

    expect(
      screen.getByText("Posts this reply as you on T-14 · Pick a base branch in web-app."),
    ).toBeInTheDocument();
    expect(screen.getByText("Go with main.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Your reply");
    await userEvent.clear(box);
    await userEvent.type(box, "Go with main, and keep the old branch.");
    await userEvent.click(screen.getByRole("button", { name: "Post as me" }));

    await waitFor(() =>
      expect(runOttoPersonAction).toHaveBeenCalledWith(
        reply,
        "Go with main, and keep the old branch.",
      ),
    );
    expect(await screen.findByTestId("otto-person-done")).toHaveTextContent(
      "Posted as you on T-14 · Pick a base branch in web-app.",
    );
  });

  it("won't post an empty reply", async () => {
    renderWithOtto(<OttoPersonActionView cardId="c1" action={reply} />);

    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    await userEvent.clear(screen.getByLabelText("Your reply"));

    expect(screen.getByRole("button", { name: "Post as me" })).toBeDisabled();
  });

  it("gives a sign-off and turns Factory on, each named on its button", async () => {
    renderWithOtto(
      <>
        <OttoPersonActionView cardId="c2" action={signOff} />
        <OttoPersonActionView cardId="c3" action={factoryOn} />
      </>,
    );

    await userEvent.click(screen.getByRole("button", { name: "Give risk-ok" }));
    await userEvent.click(screen.getByRole("button", { name: "Turn on Factory" }));

    await waitFor(() => expect(runOttoPersonAction).toHaveBeenCalledTimes(2));
    expect(vi.mocked(runOttoPersonAction).mock.calls).toEqual([
      [signOff, undefined],
      [factoryOn, undefined],
    ]);
    expect(
      await screen.findByText("You gave risk-ok on T-14 · Pick a base branch in web-app."),
    ).toBeInTheDocument();
    expect(await screen.findByText("Factory is on for web-app.")).toBeInTheDocument();
  });

  it("says what went wrong and lets the person try again", async () => {
    vi.mocked(runOttoPersonAction).mockRejectedValueOnce(
      new ApiError("Only these people can add product-ok", 403, "forbidden"),
    );
    renderWithOtto(<OttoPersonActionView cardId="c2" action={signOff} />);

    await userEvent.click(screen.getByRole("button", { name: "Give risk-ok" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't give risk-ok: You can't do this: Only these people can add product-ok. Try again.",
    );
    await userEvent.click(screen.getByRole("button", { name: "Give risk-ok" }));
    expect(await screen.findByTestId("otto-person-done")).toHaveTextContent("You gave risk-ok");
  });

  it("remembers a card already acted on, so a reload doesn't offer it again", () => {
    markPersonActionDone("c2");

    renderWithOtto(<OttoPersonActionView cardId="c2" action={signOff} />);

    expect(screen.queryByRole("button", { name: "Give risk-ok" })).toBeNull();
    expect(screen.getByTestId("otto-person-done")).toHaveTextContent("You gave risk-ok");
  });
});
