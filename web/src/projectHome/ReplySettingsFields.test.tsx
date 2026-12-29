// Allow off disables the other two boxes without clearing them; readers can change none.
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { ReplySettingsFields } from "./ReplySettingsFields";

afterEach(cleanup);

it("disables Ask and @omni while Allow is off, omits an unavailable @omni, and locks readers", () => {
  const value = { allow_lead_reply: false, ask_ticket_link: true, post_as_bot: true };
  const fields = (props: { allow: boolean; botAvailable: boolean; editable: boolean }) => (
    <ReplySettingsFields
      value={{ ...value, allow_lead_reply: props.allow }}
      botAvailable={props.botAvailable}
      editable={props.editable}
      onChange={() => undefined}
    />
  );
  const box = (name: string) => screen.getByRole("checkbox", { name });
  const ask = "Ask Lead to post link to Factory ticket";
  const view = render(fields({ allow: false, botAvailable: true, editable: true }));
  expect(box("Allow Lead to reply")).toBeEnabled();
  for (const name of [ask, "Post as @omni"]) {
    expect(box(name)).toBeDisabled();
    expect(box(name)).toBeChecked();
  }
  view.rerender(fields({ allow: true, botAvailable: false, editable: true }));
  expect(box(ask)).toBeEnabled();
  expect(screen.queryByRole("checkbox", { name: "Post as @omni" })).toBeNull();
  view.rerender(fields({ allow: true, botAvailable: true, editable: false }));
  expect(screen.getAllByRole("checkbox")).toHaveLength(3);
  for (const checkbox of screen.getAllByRole("checkbox")) expect(checkbox).toBeDisabled();
  expect(box(ask)).toBeChecked();
});
