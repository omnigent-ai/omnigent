import { expect, it } from "vitest";
import { projectFileLinkWithoutSliceKey, withProjectSliceKey } from "./projectUrl";
import { SLICE_KEY_PARAM } from "./routingKey";

const content = "/v1/projects/project/files/file/content";
const keyed = `${content}?name=a%20b&${SLICE_KEY_PARAM}=project#section`;

it("keys downloads and images once and keeps navigation links clean", () => {
  expect(withProjectSliceKey(`${content}?name=a%20b#section`)).toBe(keyed);
  expect(withProjectSliceKey(keyed)).toBe(keyed);
  expect(projectFileLinkWithoutSliceKey(content, "navigation")).toBe(content);
  expect(projectFileLinkWithoutSliceKey(keyed, "navigation")).toBe(`${content}?name=a+b#section`);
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
