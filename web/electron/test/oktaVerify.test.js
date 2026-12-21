// Tests for src/oktaVerify.js, run with `node --test`: which links the desktop hands to
// Okta Verify, and how often, and which pages it checks for a sign-in wall.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const {
  OKTA_VERIFY_INTERVAL_MS,
  createOktaVerifyOpener,
  isOktaVerifyLink,
  signInWallsFor,
  wallCheckExpression,
} = require("../src/oktaVerify");

const LINK = "com-okta-authenticator:/deviceChallenge?challengeRequest=abc";

describe("oktaVerify", () => {
  it("opens only Okta Verify's own scheme, and at most once per interval", async () => {
    let clock = 1_000;
    const opened = [];
    const open = createOktaVerifyOpener({
      openExternal: async (url) => opened.push(url),
      now: () => clock,
    });
    for (const url of [
      "com-okta-authenticator:",
      "com-okta-authenticatorx:/deviceChallenge",
      "COM-OKTA-AUTHENTICATOR:/deviceChallenge",
      "https://example.okta.com/",
      "zoommtg://zoom.us/join",
      "javascript:alert(1)",
      "file:///etc/passwd",
      `com-okta-authenticator:/${"a".repeat(9000)}`,
      undefined,
    ]) {
      assert.equal(isOktaVerifyLink(url), false, String(url));
      // oxlint-disable-next-line no-await-in-loop -- one refusal at a time
      assert.equal(await open(url), "refused", String(url));
    }
    assert.deepEqual(opened, []);
    assert.equal(await open(LINK), "opened");
    assert.equal(await open(LINK), "too_soon");
    clock += OKTA_VERIFY_INTERVAL_MS;
    assert.equal(await open(LINK), "opened");
    assert.deepEqual(opened, [LINK, LINK]);
  });

  it("checks for a wall only on its site, and asks the page for the reason alone", () => {
    assert.equal(signInWallsFor("https://example.okta.com/oauth2/v1/authorize").length, 1);
    for (const url of ["https://okta.com.evil.example/", "http://example.okta.com/", "nope"]) {
      assert.deepEqual(signInWallsFor(url), [], url);
    }
    const expression = wallCheckExpression(signInWallsFor("https://example.okta.com/"));
    assert.match(expression, /You must be on a Managed Chrome Profile/);
    // Run against a page, it answers the reason or null, never the page's text.
    const answer = (text) =>
      // oxlint-disable-next-line no-new-func -- evaluates the page expression on a stand-in page
      new Function("document", `return ${expression};`)({ body: { innerText: text } });
    assert.equal(
      answer("Sign in. You must be on a Managed Chrome Profile. Back"),
      "managed_profile",
    );
    assert.equal(answer("Sign in to your account"), null);
  });
});
