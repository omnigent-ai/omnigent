// Guards how the host Chrome browser routes' answers are told apart, through the real fetch path.
import { afterEach, describe, expect, it, vi } from "vitest";
import { callHostChromeBrowserRoute } from "./hostChromeBrowserRoute";

function answer(status: number, body: unknown): void {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(JSON.stringify(body), {
          status,
          headers: { "Content-Type": "application/json" },
        }),
    ),
  );
}

const call = () =>
  callHostChromeBrowserRoute("h1", "host_chrome", { method: "GET" }, "Only the owner.");

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("callHostChromeBrowserRoute", () => {
  it("tells a server without the route from a host it doesn't know", async () => {
    answer(404, { detail: "Not Found" });
    expect((await call()).status).toBe("server_not_supported");

    answer(404, { detail: "host not found" });
    expect(await call()).toMatchObject({ status: "not_found", error: "host not found" });

    // A server with the route that has the Chrome browser turned off says so itself.
    answer(404, {
      error: { code: "not_found", message: "The Chrome browser is turned off on this server." },
    });
    expect(await call()).toMatchObject({
      status: "not_found",
      error: "The Chrome browser is turned off on this server.",
    });
  });

  it("names the host's owner on a 403, and keeps the route's own status otherwise", async () => {
    answer(403, { detail: "Forbidden" });
    expect(await call()).toMatchObject({ status: "forbidden", error: "Only the owner." });

    answer(409, { status: "not_supported", error: "Update it." });
    expect(await call()).toMatchObject({ status: "not_supported", error: "Update it." });

    answer(200, { status: "ok", enabled: true });
    const ok = await call();
    expect(ok).toEqual({ status: "ok", fields: { status: "ok", enabled: true } });
  });
});
