import { describe, expect, it } from "vitest";

import { AVAILABLE, HIDDEN, unavailableBecause } from "@/store/paletteCommands";

import {
  ALREADY_LINKED_REASON,
  type LinkToSessionFacts,
  linkToSessionAvailability,
  chatPullRequestTarget,
  knownPullRequestDetails,
  LINK_PENDING_REASON,
} from "./model";
import { EXAMPLE_DEVICE_HOST, withPullRequestIntegrations } from "@/test/pullRequestIntegrations";

// Example Host stand-in hosts are recognized by name, as a build that registers Example Host does.
withPullRequestIntegrations({ namedCodeHosts: [EXAMPLE_DEVICE_HOST] });

const DEVICE_HOST_PR = "https://2.host.example.com/example-org/universe/pull/20002346";

describe("chatPullRequestTarget", () => {
  it("names a github.com or Example Host PR by its canonical link and number", () => {
    expect(chatPullRequestTarget("https://github.com/acme/app/pull/12?w=1#top")).toEqual({
      url: "https://github.com/acme/app/pull/12",
      number: 12,
      title: null,
      provider: "github",
    });
    expect(chatPullRequestTarget(DEVICE_HOST_PR)).toMatchObject({
      url: DEVICE_HOST_PR,
      number: 20002346,
      provider: "named-host",
    });
  });

  it.each([
    "https://github.com/acme/app/issues/12",
    "https://github.com/acme/app",
    "http://github.com/acme/app/pull/12",
    "https://0.host.example.com/o/r/pull/1",
    "https://gitlab.com/acme/app/-/merge_requests/3",
    "/c/conv_1",
    undefined,
  ])("leaves %s alone", (href) => {
    expect(chatPullRequestTarget(href)).toBeNull();
  });
});

describe("linkToSessionAvailability", () => {
  const ready: LinkToSessionFacts = {
    access: AVAILABLE,
    linked: false,
    pending: false,
    hostUnavailableReason: null,
  };
  const offline = "To link a PR, please reconnect the session’s host.";

  it.each<[string, Partial<LinkToSessionFacts>, ReturnType<typeof unavailableBecause>]>([
    ["can link", {}, AVAILABLE],
    ["has no session", { access: HIDDEN, linked: true }, HIDDEN],
    [
      "lacks edit access, before anything else",
      { access: unavailableBecause("No edit."), linked: true, pending: true },
      unavailableBecause("No edit."),
    ],
    [
      "already links it",
      { linked: true, pending: true },
      unavailableBecause(ALREADY_LINKED_REASON),
    ],
    ["is linking another", { pending: true }, unavailableBecause(LINK_PENDING_REASON)],
    [
      "needs its host, which is away",
      { hostUnavailableReason: offline },
      unavailableBecause(offline),
    ],
  ])("when the session %s", (_label, facts, expected) => {
    expect(linkToSessionAvailability({ ...ready, ...facts })).toEqual(expected);
  });
});

describe("knownPullRequestDetails", () => {
  const URL = "https://github.com/acme/app/pull/12";
  const found = (title: string) =>
    ({
      kind: "found",
      pr: {
        url: URL,
        number: 12,
        title,
        state: "OPEN",
        is_draft: false,
        repository: "acme/app",
        updated_at: null,
      },
      readAt: 1,
    }) as const;
  const selected = { url: `${URL}/`, title: "Selected title", head_ref: "topic" } as never;
  const linked = { url: URL, title: "Linked title" } as never;

  it("takes the card's read title over the session's, which it already holds if newer", () => {
    expect(
      knownPullRequestDetails(
        URL,
        { selected, linked: [linked], selectedReadAt: 1 },
        found("Read title"),
      ),
    ).toEqual({
      title: "Read title",
      headRef: "topic",
    });
  });

  it("takes the selected PR's title and branch before a linked PR's, matching its URL however written", () => {
    expect(
      knownPullRequestDetails(URL, { selected, linked: [linked], selectedReadAt: 1 }, undefined),
    ).toEqual({
      title: "Selected title",
      headRef: "topic",
    });
  });

  it("takes the card's read title, then a linked PR's, and knows no branch for either", () => {
    expect(
      knownPullRequestDetails(
        URL,
        { selected: null, linked: [linked], selectedReadAt: 0 },
        found("Read title"),
      ),
    ).toEqual({
      title: "Read title",
      headRef: null,
    });
    expect(
      knownPullRequestDetails(
        URL,
        { selected: null, linked: [linked], selectedReadAt: 0 },
        undefined,
      ),
    ).toEqual({
      title: "Linked title",
      headRef: null,
    });
  });

  it("knows nothing of another PR", () => {
    const other = {
      url: "https://github.com/acme/app/pull/99",
      title: "Other",
      head_ref: "x",
    } as never;
    expect(
      knownPullRequestDetails(
        URL,
        { selected: other, linked: [], selectedReadAt: 1 },
        { kind: "missing", readAt: 1 },
      ),
    ).toEqual({
      title: null,
      headRef: null,
    });
  });
});
