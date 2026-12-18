// Project-file links get their project's routing key; other links are left as written.
import { expect, it } from "vitest";
import { withProjectSliceKey } from "./projectUrl";
import { SLICE_KEY_PARAM } from "./routingKey";

const content = "/v1/projects/project/files/file/content";
const keyed = `${content}?name=a%20b&${SLICE_KEY_PARAM}=project#section`;

it("adds the project key once and preserves the query and fragment", () => {
  expect(withProjectSliceKey(`${content}?name=a%20b#section`)).toBe(keyed);
  expect(withProjectSliceKey(keyed)).toBe(keyed);
});

it.each([
  ["/v1/projects/project/tickets", window.location.origin],
  [`https://files.example.com${content}`, window.location.origin],
  ["#section", content],
  [content, "https://files.example.com/"],
])("leaves %s unchanged with document base %s", (href, baseHref) => {
  const base = document.createElement("base");
  base.href = baseHref;
  document.head.prepend(base);
  try {
    expect(withProjectSliceKey(href)).toBe(href);
  } finally {
    base.remove();
  }
});
