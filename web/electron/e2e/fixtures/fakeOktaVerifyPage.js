// A stand-in for a Grafana sign-in that redirects to an Okta Verify step:
// the page tries Okta Verify's custom link when it loads and when the user
// clicks "Open Okta Verify", as Okta's custom-URI challenge does.

"use strict";

const http = require("node:http");

const OKTA_VERIFY_LINK = "com-okta-authenticator:/deviceChallenge?challengeRequest=desktop-e2e";

const VERIFY_PAGE = `<!doctype html><title>Sign In</title>
<h2>Sign in with Okta FastPass</h2>
<p>Click "Open Okta Verify" on the browser prompt.</p>
<p>Didn't get a prompt?</p>
<button id="open-okta-verify" type="button">Open Okta Verify</button>
<script>
const link = ${JSON.stringify(OKTA_VERIFY_LINK)};
function launchInFrame() {
  document.getElementById("custom-uri-container")?.remove();
  const frame = document.createElement("iframe");
  frame.id = "custom-uri-container";
  frame.style.display = "none";
  frame.src = link;
  document.body.append(frame);
}
document.getElementById("open-okta-verify").addEventListener("click", () => {
  launchInFrame();
  setTimeout(() => { window.location.href = link; }, 300);
});
setTimeout(launchInFrame, 500);
</script>`;

/** @returns {Promise<{ grafanaUrl: string, verifyPath: string, close: () => Promise<void> }>} */
async function startFakeOktaVerifyPage() {
  const server = http.createServer((request, response) => {
    const url = new URL(request.url, "http://localhost");
    if (url.pathname === "/grafana") {
      response.writeHead(302, { Location: "/oauth2/v1/authorize?client_id=grafana" });
      response.end();
      return;
    }
    if (url.pathname === "/oauth2/v1/authorize") {
      response.writeHead(200, { "Content-Type": "text/html", "Cache-Control": "no-store" });
      response.end(VERIFY_PAGE);
      return;
    }
    response.writeHead(404);
    response.end();
  });
  await new Promise((resolve) => {
    server.listen(0, "127.0.0.1", resolve);
  });
  return {
    grafanaUrl: `http://localhost:${server.address().port}/grafana`,
    verifyPath: "/oauth2/v1/authorize",
    close: () =>
      new Promise((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  };
}

module.exports = { startFakeOktaVerifyPage, OKTA_VERIFY_LINK };
