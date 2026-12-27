import { describe, expect, it } from "vitest";
import {
  decodeFrame,
  fitPage,
  isRunnerOfflineClose,
  offlineRedialDelay,
  stopReasonForClose,
  frameMatchesImage,
  keyMessage,
  modifierMask,
  mouseButtonName,
  navigableStartUrl,
  pagePoint,
  pageSite,
  parseServerMessage,
  signInSite,
  chromeBrowserAttachPath,
} from "./chromeBrowserProtocol";

function encodeFrame(header: unknown, jpeg: number[]): ArrayBuffer {
  const headerBytes = new TextEncoder().encode(JSON.stringify(header));
  const bytes = new Uint8Array(4 + headerBytes.length + jpeg.length);
  new DataView(bytes.buffer).setUint32(0, headerBytes.length);
  bytes.set(headerBytes, 4);
  bytes.set(jpeg, 4 + headerBytes.length);
  return bytes.buffer;
}

const NO_MODIFIERS = { altKey: false, ctrlKey: false, metaKey: false, shiftKey: false };

describe("chromeBrowserAttachPath", () => {
  it("adds only the parameters that are set", () => {
    expect(chromeBrowserAttachPath("conv 1", false)).toBe(
      "/v1/sessions/conv%201/resources/chrome_browser/attach",
    );
    expect(chromeBrowserAttachPath("conv_1", true, "host_9")).toBe(
      "/v1/sessions/conv_1/resources/chrome_browser/attach?read_only=true&omnigent_slice_key=host_9",
    );
  });
});

describe("decodeFrame", () => {
  it("splits the header from the image", () => {
    const frame = decodeFrame(encodeFrame({ seq: 3, width: 1280, height: 800 }, [255, 216, 7]));
    expect(frame).toMatchObject({ seq: 3, width: 1280, height: 800 });
    expect(Array.from(frame!.jpeg)).toEqual([255, 216, 7]);
  });

  it("rejects truncated, oversized-header and non-numeric frames", () => {
    expect(decodeFrame(new ArrayBuffer(2))).toBeNull();
    const lying = new Uint8Array(8);
    new DataView(lying.buffer).setUint32(0, 400);
    expect(decodeFrame(lying.buffer)).toBeNull();
    expect(decodeFrame(encodeFrame({ seq: "3", width: 1, height: 1 }, []))).toBeNull();
  });
});

describe("parseServerMessage", () => {
  it("reads how new-tab requests ended, keeping only well-formed answers", () => {
    const message = parseServerMessage(
      JSON.stringify({
        type: "state",
        tab_id: "t1",
        tabs: [],
        opened_requests: { r1: "t1", r2: 7 },
        failed_requests: ["r3", null],
      }),
    );

    expect(message?.type === "state" && message.state.requests).toEqual({
      opened: { r1: "t1" },
      failed: ["r3"],
    });
  });

  it("reads whether a page opened the shown tab, leaving it out when the host doesn't say", () => {
    const state = (extra: Record<string, unknown>) => {
      const message = parseServerMessage(JSON.stringify({ type: "state", tabs: [], ...extra }));
      return message?.type === "state" ? message.state : null;
    };

    expect(state({ opened_by_page: true })?.openedByPage).toBe(true);
    expect(state({ opened_by_page: false })?.openedByPage).toBe(false);
    expect(state({})).not.toHaveProperty("openedByPage");
    expect(state({ opened_by_page: "yes" })).not.toHaveProperty("openedByPage");
  });

  it("reads state with defaults for missing fields", () => {
    expect(
      parseServerMessage(
        JSON.stringify({
          type: "state",
          url: "https://example.com/",
          title: "Home",
          can_go_back: true,
          tab_id: "t1",
          tabs: [{ id: "t1", title: "Home", url: "https://example.com/" }, { title: "no id" }],
        }),
      ),
    ).toEqual({
      type: "state",
      state: {
        url: "https://example.com/",
        title: "Home",
        canGoBack: true,
        canGoForward: false,
        loading: false,
        tabId: "t1",
        tabs: [{ id: "t1", title: "Home", url: "https://example.com/" }],
      },
    });
  });

  it("reads ready and notice, and ignores the rest", () => {
    expect(parseServerMessage('{"type":"ready","read_only":true}')).toEqual({
      type: "ready",
      readOnly: true,
      tabControls: false,
      tabRequests: false,
      designOps: [],
    });
    expect(
      parseServerMessage(
        '{"type":"ready","read_only":false,"tab_controls":true,"tab_requests":true}',
      ),
    ).toEqual({
      type: "ready",
      readOnly: false,
      tabControls: true,
      tabRequests: true,
      designOps: [],
    });
    expect(parseServerMessage('{"type":"notice","message":"hi"}')).toEqual({
      type: "notice",
      message: "hi",
    });
    expect(
      parseServerMessage(
        '{"type":"notice","message":"no","failed_tab_action":"close_tab","tab_id":"t2"}',
      ),
    ).toEqual({ type: "notice", message: "no", failed: { action: "close_tab", tabId: "t2" } });
    expect(
      parseServerMessage('{"type":"notice","message":"no","failed_tab_action":"zoom"}'),
    ).toEqual({ type: "notice", message: "no" });
    // A new tab that didn't open has no tab yet.
    expect(
      parseServerMessage('{"type":"notice","message":"no","failed_tab_action":"new_tab"}'),
    ).toEqual({ type: "notice", message: "no", failed: { action: "new_tab" } });
    expect(parseServerMessage('{"type":"future"}')).toBeNull();
    expect(parseServerMessage("not json")).toBeNull();
  });

  it("reads the design operations a runner answers, and their results", () => {
    // Only the operations this build knows; anything else in the list is a newer runner's.
    expect(
      parseServerMessage('{"type":"ready","read_only":false,"design_ops":["hit_test","later"]}'),
    ).toMatchObject({ type: "ready", designOps: ["hit_test"] });
    expect(parseServerMessage('{"type":"ready","design_ops":"hit_test"}')).toMatchObject({
      designOps: [],
    });
    expect(
      parseServerMessage('{"type":"design_result","id":"d1","result":"{\\"key\\":\\"e1\\"}"}'),
    ).toEqual({ type: "design_result", id: "d1", result: '{"key":"e1"}' });
    expect(parseServerMessage('{"type":"design_result","id":"d2","error":"Gone."}')).toEqual({
      type: "design_result",
      id: "d2",
      error: "Gone.",
    });
    // An answer that's neither still settles its request.
    expect(parseServerMessage('{"type":"design_result","id":"d3","result":7}')).toEqual({
      type: "design_result",
      id: "d3",
      error: "The browser didn't answer.",
    });
    expect(parseServerMessage('{"type":"design_result","result":"null"}')).toBeNull();
  });

  it("reads a profile status and drops unknown statuses", () => {
    expect(parseServerMessage('{"type":"profile","status":"needs_setup"}')).toEqual({
      type: "profile",
      profile: { status: "needs_setup" },
    });
    expect(
      parseServerMessage(
        JSON.stringify({
          type: "profile",
          status: "setting_up",
          message: "Finish signing in.",
          started_by_session: "conv_2",
        }),
      ),
    ).toEqual({
      type: "profile",
      profile: { status: "setting_up", message: "Finish signing in.", startedBySession: "conv_2" },
    });
    expect(
      parseServerMessage('{"type":"profile","status":"setting_up","close_when_done":true}'),
    ).toEqual({ type: "profile", profile: { status: "setting_up", closeWhenDone: true } });
    expect(parseServerMessage('{"type":"profile","status":"future"}')).toBeNull();
  });
});

describe("frameMatchesImage", () => {
  it("accepts a picture of the header's shape at any pixel density", () => {
    expect(frameMatchesImage({ width: 576, height: 860 }, { width: 576, height: 860 })).toBe(true);
    expect(frameMatchesImage({ width: 576, height: 860 }, { width: 1152, height: 1720 })).toBe(
      true,
    );
    // Rounding of the page size to whole pixels.
    expect(frameMatchesImage({ width: 577, height: 860 }, { width: 1153, height: 1720 })).toBe(
      true,
    );
  });

  it("rejects a picture of another shape, such as a backgrounded tab's old one", () => {
    expect(frameMatchesImage({ width: 576, height: 860 }, { width: 576, height: 321 })).toBe(false);
    expect(frameMatchesImage({ width: 576, height: 900 }, { width: 1280, height: 713 })).toBe(
      false,
    );
    expect(frameMatchesImage({ width: 0, height: 0 }, { width: 576, height: 321 })).toBe(false);
  });
});

describe("stopReasonForClose", () => {
  it("stops for a missing browser, a non-owner or a refusal", () => {
    expect(stopReasonForClose(4404)).toBe("not-configured");
    expect(stopReasonForClose(4403)).toBe("owner-only");
    expect(stopReasonForClose(1008)).toBe("refused");
  });

  it("stops for a normal close before ready, which an older runner sends", () => {
    expect(stopReasonForClose(1000, false)).toBe("unsupported");
    expect(stopReasonForClose(1000, true)).toBeNull();
  });

  it("dials again after any other close", () => {
    expect(stopReasonForClose(4503)).toBeNull();
    expect(stopReasonForClose(4405)).toBeNull();
    expect(stopReasonForClose(4502)).toBeNull();
    expect(stopReasonForClose(1006)).toBeNull();
  });
});

describe("offline redial", () => {
  it("recognises the offline close and backs off up to 30 seconds", () => {
    expect(isRunnerOfflineClose(4503)).toBe(true);
    expect(isRunnerOfflineClose(4502)).toBe(false);
    expect([1, 2, 3, 4, 5, 6, 10].map(offlineRedialDelay)).toEqual([
      2_000, 4_000, 8_000, 16_000, 30_000, 30_000, 30_000,
    ]);
  });
});

describe("pointer mapping", () => {
  it("fits the page inside the stage keeping its shape", () => {
    expect(fitPage({ width: 1000, height: 500 }, { width: 500, height: 500 })).toEqual({
      width: 500,
      height: 250,
    });
    expect(fitPage({ width: 0, height: 500 }, { width: 500, height: 500 })).toEqual({
      width: 0,
      height: 0,
    });
  });

  it("maps a pointer on the drawn canvas to page pixels", () => {
    const drawn = { left: 100, top: 50, width: 500, height: 250 };
    expect(pagePoint({ x: 350, y: 175 }, drawn, { width: 1000, height: 500 })).toEqual({
      x: 500,
      y: 250,
    });
  });

  it("names buttons and packs modifiers the way DevTools expects", () => {
    expect([0, 1, 2, 3].map(mouseButtonName)).toEqual(["left", "middle", "right", "none"]);
    expect(modifierMask({ ...NO_MODIFIERS, ctrlKey: true, shiftKey: true })).toBe(10);
    expect(modifierMask({ ...NO_MODIFIERS, altKey: true, metaKey: true })).toBe(5);
  });
});

describe("keyMessage", () => {
  it("types a character on press but not on release", () => {
    const key = { ...NO_MODIFIERS, key: "a", code: "KeyA", keyCode: 65 };
    expect(keyMessage(key, "down")).toMatchObject({ event: "down", text: "a", key_code: 65 });
    expect(keyMessage(key, "up")).not.toHaveProperty("text");
  });

  it("sends Enter as a carriage return and shortcuts without text", () => {
    expect(
      keyMessage({ ...NO_MODIFIERS, key: "Enter", code: "Enter", keyCode: 13 }, "down").text,
    ).toBe("\r");
    const selectAll = { ...NO_MODIFIERS, ctrlKey: true, key: "a", code: "KeyA", keyCode: 65 };
    expect(keyMessage(selectAll, "down")).not.toHaveProperty("text");
    expect(
      keyMessage({ ...NO_MODIFIERS, key: "ArrowUp", code: "ArrowUp", keyCode: 38 }, "down"),
    ).not.toHaveProperty("text");
  });

  it("accepts only an http(s) start page with a host, as the runner's navigable_url does", () => {
    expect(navigableStartUrl("  https://sso.example.com/start?x=1 ")).toBe(
      "https://sso.example.com/start?x=1",
    );
    expect(navigableStartUrl("http://localhost:8080/")).toBe("http://localhost:8080/");
    // Loose forms the URL parser fills in are sent normalized, as the server reads them.
    expect(navigableStartUrl("https:sso.example.com")).toBe("https://sso.example.com/");
    expect(navigableStartUrl("https:/sso.example.com/a")).toBe("https://sso.example.com/a");
    for (const refused of [
      "",
      "sso.example.com",
      "javascript:alert(1)",
      "file:///etc/passwd",
      "chrome://settings",
      "about:blank",
      `https://example.com/${"a".repeat(8200)}`,
    ]) {
      expect(navigableStartUrl(refused)).toBeNull();
    }
  });

  it("turns a typed or pasted site into a bare domain", () => {
    expect(signInSite(" Example.COM ")).toBe("example.com");
    expect(signInSite("https://Mail.Example.net:8443/inbox?x=1")).toBe("mail.example.net");
    expect(signInSite("app.example.com/path")).toBe("app.example.com");
    expect(signInSite("localhost")).toBe("localhost");
    for (const refused of [
      "",
      "*.example.com",
      "com",
      "ftp://example.com",
      "exa mple.com",
      "[::1]",
    ]) {
      expect(signInSite(refused)).toBeNull();
    }
    expect(pageSite("https://docs.example.com/d/1")).toBe("docs.example.com");
    expect(pageSite("about:blank")).toBeNull();
    expect(pageSite("chrome://settings")).toBeNull();
  });
});
