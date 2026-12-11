// Annotate on a React dev build: what the page's React says about a pick, and its step out to
// the parent component.
import { afterEach, describe, expect, it, vi } from "vitest";
import type * as DesignOutboxModule from "./designOutbox";

const queued = vi.hoisted(() =>
  vi.fn((_request: { label: string; text: string; files?: File[] }) => "id"),
);
vi.mock("./designOutbox", async (importOriginal) => ({
  ...(await importOriginal<typeof DesignOutboxModule>()),
  queueDesignRequest: queued,
}));

import { setTabDesignPlatform, type DesignPage, type DesignPlatform } from "./designPlatform";
import { editDrafts, openTool, resetDesignTools, tabTools } from "./designToolsStore";
import {
  canPickEnclosingComponent,
  isSteppingOut,
  pickElement,
  PARENT_REPLY_MAX,
  pickEnclosingComponent,
  REACT_REPLY_MAX,
  SENDING,
  sendAnnotation,
} from "./toolActions";
import { toolSession } from "./toolSession";

const TAB = "browser-tab:conv_1:tab_1";
const replies: string[] = [];
const ran: string[] = [];
const answer = async (done: string) => {
  ran.push(done);
  return replies.shift() ?? "";
};
const designPage: DesignPage = {
  hitTest: (x, y) => answer(`hit ${x},${y}`),
  scroll: () => answer("scroll"),
};
const element = vi.fn(async () => new File(["png"], "element.png"));
const capture: DesignPlatform["capture"] = {
  screenshot: async () => new File(["png"], "d.png"),
  element,
};

/** A platform whose page also answers React's operations from `answers`. */
function withReact(answers: Partial<DesignPage>) {
  return setTabDesignPlatform(TAB, { page: async () => ({ ...designPage, ...answers }), capture });
}

const session = () => toolSession(TAB)!;
const HIT = {
  element: { tag: "button", text: "Buy" },
  rect: { x: 1, y: 2, width: 3, height: 4 },
  key: "e1",
};
const BUTTON = {
  components: ["BuyButton", "Cart"],
  source: { file: "src/BuyButton.tsx", line: 12, column: 5 },
  enclosing: true,
};
const CART = { components: ["Cart"], source: { file: "src/Cart.tsx", line: 4 } };
const CART_HIT = {
  element: { tag: "section", classes: ".cart" },
  rect: { x: 0, y: 0, width: 50, height: 60 },
  key: "e9",
};
const flush = () =>
  new Promise<void>((resolve) => {
    setTimeout(resolve, 0);
  });

let unregister = () => {};
afterEach(() => {
  unregister();
  resetDesignTools();
  queued.mockClear();
  element.mockClear();
  replies.length = 0;
  ran.length = 0;
});

describe("Annotate on a React page", () => {
  it("adds what React says to the pick, and names the component and source", async () => {
    const react = vi.fn(async () => JSON.stringify(BUTTON));
    unregister = withReact({ react });
    openTool(TAB, "annotate");
    replies.push(JSON.stringify(HIT));
    await pickElement(session(), 2, 3);
    expect(react).toHaveBeenCalledWith({ key: "e1" });
    expect(tabTools(TAB).picked?.react?.components).toEqual(["BuyButton", "Cart"]);
    expect(canPickEnclosingComponent(tabTools(TAB).picked)).toBe(true);
    editDrafts(TAB, { request: "Make it green" });
    replies.push(JSON.stringify(HIT));
    await expect(sendAnnotation(session())).resolves.toBe(SENDING);
    const { text } = queued.mock.calls[0]![0];
    expect(text).toContain('React component: "BuyButton" (in "Cart")');
    expect(text).toContain('Source: "src/BuyButton.tsx:12:5"');
    expect(text).toMatch(/\n---$/);
  });

  it("sends what React says even when its lookup answers only after Send was pressed", async () => {
    let answerLookup!: (json: string) => void;
    unregister = withReact({
      react: () =>
        new Promise<string>((resolve) => {
          answerLookup = resolve;
        }),
    });
    openTool(TAB, "annotate");
    replies.push(JSON.stringify(HIT));
    const picking = pickElement(session(), 2, 3);
    await flush();
    editDrafts(TAB, { request: "Make it green" });
    replies.push(JSON.stringify(HIT));
    // The screenshot takes a moment; the lookup lands meanwhile.
    element.mockImplementationOnce(async () => {
      answerLookup(JSON.stringify(BUTTON));
      await flush();
      return new File(["png"], "element.png");
    });
    await expect(sendAnnotation(session())).resolves.toBe(SENDING);
    await picking;
    expect(queued.mock.calls[0]![0].text).toContain('Source: "src/BuyButton.tsx:12:5"');
  });

  it("sends the DOM details alone when the pick's lookup never answers", async () => {
    vi.useFakeTimers();
    try {
      unregister = withReact({
        react: () =>
          new Promise<string>(() => {
            // never answers
          }),
      });
      openTool(TAB, "annotate");
      replies.push(JSON.stringify(HIT));
      void pickElement(session(), 2, 3);
      await vi.advanceTimersByTimeAsync(0);
      editDrafts(TAB, { request: "Make it green" });
      replies.push(JSON.stringify(HIT));
      const sending = sendAnnotation(session());
      await vi.advanceTimersByTimeAsync(4000);
      await expect(sending).resolves.toBe(SENDING);
      expect(queued.mock.calls[0]![0].text).not.toContain("React");
    } finally {
      vi.useRealTimers();
    }
  });

  it("lends the hovered element's names to a pick of the same element", async () => {
    let reply!: (json: string) => void;
    unregister = withReact({
      react: () =>
        new Promise<string>((resolve) => {
          reply = resolve;
        }),
    });
    openTool(TAB, "annotate");
    replies.push(JSON.stringify(HIT));
    const hovered = { ...HIT, react: { components: ["BuyButton"] } };
    const picking = pickElement(session(), 2, 3, hovered);
    await flush();
    expect(tabTools(TAB).picked?.react?.components).toEqual(["BuyButton"]);
    reply(JSON.stringify(BUTTON));
    await picking;
    expect(tabTools(TAB).picked?.react?.components).toEqual(["BuyButton", "Cart"]);
  });

  it.each([
    ["has no React", { react: async () => "null" }],
    ["can't say", {}],
    [
      "answers with more than a real reply",
      { react: async () => JSON.stringify({ ...BUTTON, components: ["x".repeat(70_000)] }) },
    ],
  ])("sends the DOM details alone where the page %s", async (_case, answers) => {
    unregister = withReact(answers);
    openTool(TAB, "annotate");
    replies.push(JSON.stringify(HIT));
    await pickElement(session(), 2, 3);
    expect(tabTools(TAB).picked?.react).toBeUndefined();
    expect(canPickEnclosingComponent(tabTools(TAB).picked)).toBe(false);
    await expect(pickEnclosingComponent(session())).resolves.toBe(false);
  });

  it("doesn't put React's answer on a pick that changed meanwhile", async () => {
    let reply!: (json: string) => void;
    unregister = withReact({
      react: () =>
        new Promise<string>((resolve) => {
          reply = resolve;
        }),
    });
    openTool(TAB, "annotate");
    replies.push(JSON.stringify(HIT));
    const picking = pickElement(session(), 2, 3);
    await flush();
    editDrafts(TAB, { picked: { ...CART_HIT, at: { x: 1, y: 1 } } });
    reply(JSON.stringify(BUTTON));
    await picking;
    expect(tabTools(TAB).picked).toMatchObject({ key: "e9" });
    expect(tabTools(TAB).picked?.react).toBeUndefined();
  });

  it("steps out to the parent component, and Send waits for the step", async () => {
    let step!: (json: string) => void;
    const reactParent = vi.fn(
      () =>
        new Promise<string>((resolve) => {
          step = resolve;
        }),
    );
    const elementRect = vi.fn(async () => JSON.stringify({ x: 7, y: 8, width: 50, height: 60 }));
    unregister = withReact({ react: async () => JSON.stringify(BUTTON), reactParent, elementRect });
    openTool(TAB, "annotate");
    replies.push(JSON.stringify(HIT));
    await pickElement(session(), 2, 3);
    editDrafts(TAB, { request: "Tighten the spacing" });
    const stepping = pickEnclosingComponent(session());
    await flush();
    expect(reactParent).toHaveBeenCalledWith("e1");
    expect(isSteppingOut(session())).toBe(true);
    await expect(sendAnnotation(session())).resolves.toBeNull();
    expect(queued).not.toHaveBeenCalled();
    step(JSON.stringify({ ...CART_HIT, react: CART }));
    await expect(stepping).resolves.toBe(true);
    expect(isSteppingOut(session())).toBe(false);
    const stepped = tabTools(TAB).picked;
    expect(stepped).toMatchObject({ key: "e9", element: { tag: "section" } });
    expect(stepped?.at).toBeUndefined();
    expect(canPickEnclosingComponent(stepped)).toBe(false);
    expect(tabTools(TAB).request).toBe("Tighten the spacing");
    ran.length = 0;
    await expect(sendAnnotation(session())).resolves.toBe(SENDING);
    // Its screenshot is where that element is now, found by its key, not under the click.
    expect(elementRect).toHaveBeenCalledWith("e9");
    expect(element).toHaveBeenCalledWith(TAB, { x: 7, y: 8, width: 50, height: 60 });
    expect(ran).toEqual([]);
    expect(queued.mock.calls[0]![0].text).toContain('React component: "Cart"');
  });

  it("steps out when the pick's full details arrive meanwhile", async () => {
    let full!: (json: string) => void;
    let step!: (json: string) => void;
    unregister = withReact({
      react: () =>
        new Promise<string>((resolve) => {
          full = resolve;
        }),
      reactParent: () =>
        new Promise<string>((resolve) => {
          step = resolve;
        }),
    });
    openTool(TAB, "annotate");
    replies.push(JSON.stringify(HIT));
    // Hovering named it, so the step is offered while the full lookup is still out.
    const hovered = { ...HIT, react: { components: ["BuyButton"], enclosing: true as const } };
    const picking = pickElement(session(), 2, 3, hovered);
    await flush();
    expect(canPickEnclosingComponent(tabTools(TAB).picked)).toBe(true);
    const stepping = pickEnclosingComponent(session());
    await flush();
    // The details land as a new object for the same element.
    full(JSON.stringify(BUTTON));
    await picking;
    expect(tabTools(TAB).picked?.react?.source).toBeDefined();
    step(JSON.stringify({ ...CART_HIT, react: CART }));
    await expect(stepping).resolves.toBe(true);
    expect(tabTools(TAB).picked).toMatchObject({ key: "e9", element: { tag: "section" } });
  });

  it("drops a step-out reply that lands after the pick changed, and clears the stepping state", async () => {
    let step!: (json: string) => void;
    unregister = withReact({
      react: async () => JSON.stringify(BUTTON),
      reactParent: () =>
        new Promise<string>((resolve) => {
          step = resolve;
        }),
    });
    openTool(TAB, "annotate");
    replies.push(JSON.stringify(HIT));
    await pickElement(session(), 2, 3);
    const stepping = pickEnclosingComponent(session());
    await flush();
    // The user clears the pick and points at something else while the page is answering.
    session().edit({ picked: null });
    replies.push(JSON.stringify({ ...HIT, key: "e5" }));
    await pickElement(session(), 4, 5);
    step(JSON.stringify({ ...CART_HIT, react: CART }));
    await expect(stepping).resolves.toBe(false);
    expect(tabTools(TAB).picked).toMatchObject({ key: "e5" });
    expect(isSteppingOut(session())).toBe(false);
  });

  it("takes a step-out reply whose React part is near the cap, with the DOM hit beside it", async () => {
    const near = { ...CART, components: ["x".repeat(REACT_REPLY_MAX - 1000)] };
    unregister = withReact({
      react: async () => JSON.stringify(BUTTON),
      reactParent: async () => JSON.stringify({ ...CART_HIT, react: near }),
    });
    openTool(TAB, "annotate");
    replies.push(JSON.stringify(HIT));
    await pickElement(session(), 2, 3);
    await expect(pickEnclosingComponent(session())).resolves.toBe(true);
    expect(tabTools(TAB).picked).toMatchObject({ key: "e9" });
  });

  it("keeps the pick when the step-out reply names no element key", async () => {
    const { key: _key, ...keyless } = CART_HIT;
    unregister = withReact({
      react: async () => JSON.stringify(BUTTON),
      reactParent: async () => JSON.stringify({ ...keyless, react: CART }),
    });
    openTool(TAB, "annotate");
    replies.push(JSON.stringify(HIT));
    await pickElement(session(), 2, 3);
    await expect(pickEnclosingComponent(session())).resolves.toBe(false);
    expect(tabTools(TAB).picked).toMatchObject({ key: "e1" });
  });

  it("refuses a second step while the first is still finding the page", async () => {
    unregister = withReact({
      react: async () => JSON.stringify(BUTTON),
      reactParent: async () => JSON.stringify({ ...CART_HIT, react: CART }),
    });
    openTool(TAB, "annotate");
    replies.push(JSON.stringify(HIT));
    await pickElement(session(), 2, 3);
    const first = pickEnclosingComponent(session());
    expect(isSteppingOut(session())).toBe(true);
    await expect(pickEnclosingComponent(session())).resolves.toBe(false);
    await expect(first).resolves.toBe(true);
    expect(isSteppingOut(session())).toBe(false);
  });

  it("keeps the pick when the page's step-out reply is oversized", async () => {
    unregister = withReact({
      react: async () => JSON.stringify(BUTTON),
      reactParent: async () => JSON.stringify({ ...CART_HIT, pad: "x".repeat(PARENT_REPLY_MAX) }),
    });
    openTool(TAB, "annotate");
    replies.push(JSON.stringify(HIT));
    await pickElement(session(), 2, 3);
    await expect(pickEnclosingComponent(session())).resolves.toBe(false);
    expect(tabTools(TAB).picked).toMatchObject({ key: "e1" });
  });

  it("keeps the pick when the page can't step out", async () => {
    unregister = withReact({
      react: async () => JSON.stringify(BUTTON),
      reactParent: async () => "null",
    });
    openTool(TAB, "annotate");
    replies.push(JSON.stringify(HIT));
    await pickElement(session(), 2, 3);
    await expect(pickEnclosingComponent(session())).resolves.toBe(false);
    expect(tabTools(TAB).picked).toMatchObject({ key: "e1" });
  });
});
