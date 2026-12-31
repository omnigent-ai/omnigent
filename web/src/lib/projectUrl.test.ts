// Guards project-file viewer state, downloads, routing keys, and pin identity.
import { expect, it } from "vitest";
import {
  projectFileContentViewerUrl,
  projectFileLinkWithoutSliceKey,
  projectViewerLinkWithoutSliceKey,
  withProjectSliceKey,
} from "./projectUrl";
import { SLICE_KEY_PARAM } from "./routingKey";

const content = "/v1/projects/project/files/file/content";
const keyed = `${content}?name=a%20b&${SLICE_KEY_PARAM}=project#section`;

it("keys downloads and images once and keeps navigation links clean", () => {
  expect(withProjectSliceKey(`${content}?name=a%20b#section`)).toBe(keyed);
  expect(withProjectSliceKey(keyed)).toBe(keyed);
  expect(projectViewerLinkWithoutSliceKey(keyed)).toBeNull();
  expect(projectFileLinkWithoutSliceKey(content, "navigation")).toBe(content);
  expect(projectFileLinkWithoutSliceKey(keyed, "navigation")).toBe(`${content}?name=a%20b#section`);
});

it("strips another project's key for navigation but keeps the pin distinct", () => {
  const href = `${content}?name=a%20b&${SLICE_KEY_PARAM}=other#section`;
  expect(projectFileLinkWithoutSliceKey(href, "pin")).toBeNull();
  expect(projectFileLinkWithoutSliceKey(href, "navigation")).toBe(`${content}?name=a%20b#section`);
});

const key = `${SLICE_KEY_PARAM}=project`;
it.each([
  [`?${key}&comment=a%20b`, "?comment=a%20b"],
  [`?name=a%2fb&${key}&comment=a%20b`, "?name=a%2fb&comment=a%20b"],
  [`?${key}`, ""],
  [`?${key}&comment=a%20b&${key}`, "?comment=a%20b"],
])("removes only the routing key from %s during navigation", (query, expected) => {
  const file = `${window.location.origin}${content}`;
  expect(projectFileLinkWithoutSliceKey(`${file}${query}#section`, "navigation")).toBe(
    `${file}${expected}#section`,
  );
  const viewer = "/mount/projects/Example?artifact=file&";
  expect(projectViewerLinkWithoutSliceKey(`${viewer}${query.slice(1)}#section`)).toBe(
    `${viewer.slice(0, -1)}${expected.replace("?", "&")}#section`,
  );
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

it("keeps query-based content downloads out of viewer navigation", () => {
  for (const query of ["?download=1", "?download", "?comment=target&download=1"]) {
    expect(projectFileContentViewerUrl(`${content}${query}`)).toBeNull();
    expect(projectFileContentViewerUrl(`${window.location.origin}${content}${query}`)).toBeNull();
  }
});

it("preserves content comment targets and supported viewer state", () => {
  const viewer = projectFileContentViewerUrl(
    `${content}?comment=target%20review&ticket=ticket&full=1&${SLICE_KEY_PARAM}=project&ignored=1#section`,
    (path) => `/workspace/omnigent${path}`,
  )!;
  expect(viewer.pathname).toBe("/workspace/omnigent/projects/project");
  expect(Object.fromEntries(viewer.searchParams)).toEqual({
    projectId: "project",
    artifact: "file",
    comment: "target review",
    ticket: "ticket",
    full: "1",
  });
  expect(viewer.hash).toBe("");
});
