import { describe, expect, it } from "vitest";

import { AVAILABLE, HIDDEN, unavailableBecause } from "@/store/paletteCommands";

import {
  ALREADY_LINKED_REASON,
  chatLinkOutcomeMessage,
  chatShowsLinkButton,
  type LinkToSessionFacts,
  linkToSessionAvailability,
  chatPullRequestTarget,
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

describe("chatShowsLinkButton", () => {
  const idle = { status: "idle" } as const;
  it.each([
    ["an unlinked PR", { membershipKnown: true, linked: false, state: idle }, true],
    [
      "before the session's list answers",
      { membershipKnown: false, linked: false, state: idle },
      false,
    ],
    ["a linked PR", { membershipKnown: true, linked: true, state: idle }, false],
    // The link shows the PR as linked at once; the button stays to show it running.
    [
      "its own link, running",
      { membershipKnown: true, linked: true, state: { status: "pending" } },
      true,
    ],
    [
      "a failed link, to try again",
      { membershipKnown: true, linked: false, state: { status: "failed", message: "No." } },
      true,
    ],
    [
      "a link the server refused this user",
      {
        membershipKnown: true,
        linked: false,
        state: { status: "failed", message: "No.", refused: true },
      },
      false,
    ],
  ] as const)("for %s", (_label, facts, shown) => {
    expect(chatShowsLinkButton(facts)).toBe(shown);
  });
});

describe("chatLinkOutcomeMessage", () => {
  it.each([
    [
      { status: "linked", url: "https://github.com/acme/app/pull/12" },
      "Linked acme/app#12 to this session",
    ],
    [{ status: "failed", message: "Not found." }, "Couldn’t link acme/app#12: Not found."],
    [{ status: "busy" }, LINK_PENDING_REASON],
    // A newer change to the PR took over and speaks for itself.
    [{ status: "overtaken" }, null],
    [null, null],
  ] as const)("for %j", (outcome, message) => {
    expect(chatLinkOutcomeMessage(outcome, "acme/app#12")).toBe(message);
  });
});
