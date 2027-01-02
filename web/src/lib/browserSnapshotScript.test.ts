// The snapshot script the web tab and the desktop share (electron/src/browserActionScript.mjs).
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { buildBrowserActionScript } from "../../electron/src/browserActionScript.mjs";

beforeAll(() => {
  // jsdom lays nothing out: every element gets a box, as rendered ones have, except a
  // display: contents one, which has none of its own (a 0x0 rect, as in a browser). A
  // test places one with data-x / data-y (viewport coordinates).
  Element.prototype.getBoundingClientRect = function box(this: Element) {
    const size = getComputedStyle(this).display === "contents" ? 0 : 10;
    const x = Number(this.getAttribute("data-x") ?? 0);
    const y = Number(this.getAttribute("data-y") ?? 0);
    return {
      x,
      y,
      width: size,
      height: size,
      top: y,
      left: x,
      right: x + size,
      bottom: y + size,
    } as DOMRect;
  };
  // Nor does it render text: innerText is what textContent says here.
  Object.defineProperty(HTMLElement.prototype, "innerText", {
    configurable: true,
    get(this: HTMLElement) {
      return this.textContent ?? "";
    },
  });
});

afterEach(() => {
  document.body.innerHTML = "";
});

/** The whole tree, its viewport line first. */
function fullTree(): string {
  const raw = new Function(`return ${buildBrowserActionScript("snapshot")}`)() as string;
  return (JSON.parse(raw) as { tree: string }).tree;
}

/** The tree's element lines (after its viewport line). */
function snapshot(): string {
  const [viewport, ...lines] = fullTree().split("\n");
  expect(viewport).toMatch(/^viewport: \d+–\d+ of \d+px$/);
  return lines.join("\n");
}

describe("the page snapshot", () => {
  it("walks through display: contents boxes to what they hold", () => {
    document.body.innerHTML =
      '<main><div style="display: contents"><div style="display: contents">' +
      "<h2>Store</h2><button>Pizza</button></div></div></main>";
    expect(snapshot()).toBe(
      [
        '- main "StorePizza" [ref=1]',
        '  - heading "Store" [ref=2]',
        '  - button "Pizza" [ref=3]',
      ].join("\n"),
    );
  });

  it("says what controls are set to, but never a password", () => {
    document.body.innerHTML =
      '<input type="checkbox" aria-label="Agree" checked>' +
      '<input type="radio" aria-label="Small">' +
      '<div role="switch" aria-label="Dark" aria-checked="true"></div>' +
      '<input aria-label="Name" value="Ada">' +
      '<textarea aria-label="Note">Hi</textarea>' +
      '<input type="password" aria-label="Secret" value="hunter2">' +
      '<span id="env">Env</span><div role="combobox" aria-labelledby="env" tabindex="0">staging</div>' +
      '<div role="combobox" aria-label="Search"><input aria-label="Query" value="x"></div>' +
      '<div role="combobox" tabindex="0">staging</div>' +
      '<div role="combobox" aria-label="Stage" aria-expanded="true">dev<div>dev</div><div>prod</div></div>' +
      '<div role="combobox" aria-label="Pick"><div role="option">a</div></div>';
    const tree = snapshot();
    expect(tree).toContain('- checkbox "Agree" [checked] [ref=1]');
    expect(tree).toContain('- radio "Small" [unchecked] [ref=2]');
    expect(tree).toContain('- switch "Dark" [checked] [ref=3]');
    expect(tree).toContain('- textbox "Name" [value="Ada"] [ref=4]');
    expect(tree).toContain('- textbox "Note" [value="Hi"] [ref=5]');
    expect(tree).toContain('- textbox "Secret" [ref=6]');
    expect(tree).toContain('- combobox "Env" [value="staging"] [ref=7]');
    expect(tree).toContain('- combobox "Search" [ref=8]');
    expect(tree).toContain('- combobox [value="staging"] [ref=10]\n- combobox "Stage" [ref=11]');
    expect(tree).toMatch(/- combobox "Pick" \[ref=\d+\]\n/);
    expect(tree).not.toContain("hunter2");
  });

  it("gives an open menu's items refs, though the page gives them no role", () => {
    document.body.innerHTML =
      "<style>.item { cursor: pointer; }</style>" +
      '<span id="account-label">Account</span>' +
      '<div role="combobox" aria-labelledby="account-label" aria-expanded="true" tabindex="0">Select an account</div>' +
      '<div class="menu"><div class="item">dev</div><div class="item">staging</div><div class="item">prod</div></div>';
    const tree = snapshot();
    const items = ["dev", "staging", "prod"];
    expect(items.filter((item) => new RegExp(`"${item}"[^\\n]*\\[ref=\\d+\\]`).test(tree))).toEqual(
      items,
    );
  });

  it("names a select by its label and says which option is chosen", () => {
    document.body.innerHTML =
      '<label for="region">Region</label>' +
      '<select id="region"><option value="">Select a region</option><option>north</option>' +
      "<option selected>south</option><option>east</option></select>";
    expect(snapshot()).toMatch(/- combobox "Region" \[value="south"\] \[ref=\d+\]/);
  });

  it("lists a clickable box with no role once, where its pointer cursor starts", () => {
    const accounts = [
      "us-east-1 production account",
      "us-west-2 staging account",
      "eu-central-1 development account",
    ];
    // What a box holds inherits its cursor, as in a browser.
    document.body.innerHTML =
      "<style>.item, .item * { cursor: pointer; }</style>" +
      '<div class="item"><span>Deploy</span> <b>now</b></div>' +
      '<button><span class="item">Save</span></button>' +
      `<div class="item"><h3>Canary</h3><span>${"failed at stage canary ".repeat(5)}</span></div>` +
      `<div class="item">${"x".repeat(80)}</div>` +
      '<div role="menu" class="item"><div>dev</div><div>prod</div></div>' +
      '<div class="item" id="account">Account<div style="display: none">Profile</div></div>' +
      '<ul><li><div class="item">Deploy</div></li></ul>' +
      `<div class="item"><div>${accounts.map((account) => `<div>${account}</div>`).join("")}</div></div>`;
    // jsdom renders nothing: innerText leaves out what a browser hides.
    Object.defineProperty(document.getElementById("account")!, "innerText", { value: "Account" });
    expect(snapshot()).toBe(
      [
        '- generic "Deploy now" [cursor=pointer] [ref=1]',
        '- button "Save" [ref=2]',
        // A name cut short would hide the rest of what it holds.
        "- generic [cursor=pointer] [ref=3]",
        '  - heading "Canary" [ref=4]',
        `  - text "${"failed at stage canary ".repeat(5).trim()}"`,
        `- generic "${"x".repeat(80)}" [cursor=pointer] [ref=5]`,
        '- menu "devprod" [ref=6]',
        '  - generic "dev" [cursor=pointer] [ref=7]',
        '  - generic "prod" [cursor=pointer] [ref=8]',
        '- generic "Account" [cursor=pointer] [ref=9]',
        // Clicking the item by ref would not reach the box inside it.
        '- list "Deploy" [ref=10]',
        '  - listitem "Deploy" [ref=11]',
        '    - generic "Deploy" [cursor=pointer] [ref=12]',
        // A box too long to name leaves the boxes it holds listed, if they have names.
        "- generic [cursor=pointer] [ref=13]",
        ...accounts.map(
          (account, i) => `  - generic "${account}" [cursor=pointer] [ref=${14 + i}]`,
        ),
      ].join("\n"),
    );
  });

  it("makes nothing clickable for a cursor the page sets on its body", () => {
    document.body.style.cursor = "pointer";
    try {
      document.body.innerHTML =
        "<style>body * { cursor: pointer; }</style><div>Home</div><button>Go</button>";
      expect(snapshot()).toBe(['- text "Home"', '- button "Go" [ref=1]'].join("\n"));
    } finally {
      document.body.style.cursor = "";
    }
  });

  it("names a field by its label, and lists a select's options without refs", () => {
    const countries = Array.from({ length: 25 }, (_, i) => `<option>Country ${i}</option>`);
    document.body.innerHTML =
      '<label for="q">Query</label><input id="q" placeholder="Search">' +
      "<label>Size <select><option>small</option><option hidden>medium</option><option>large</option>" +
      '<option style="display: none">huge</option><optgroup hidden><option>tiny</option></optgroup></select></label>' +
      `<select><option value="">Pick one</option></select><select aria-label="Country">${countries.join("")}</select>`;
    const lines = snapshot().split("\n");
    expect(lines.slice(0, 9)).toEqual([
      '- label "Query" [ref=1]',
      '- textbox "Query" [ref=2]',
      '- label "Size" [ref=3]',
      '  - combobox "Size" [value="small"] [ref=4]',
      '    - option "small"',
      '    - option "large"',
      '- combobox [value="Pick one"] [ref=5]',
      '  - option "Pick one"',
      '- combobox "Country" [value="Country 0"] [ref=6]',
    ]);
    expect(lines.slice(9)).toEqual([
      ...Array.from({ length: 20 }, (_, i) => `  - option "Country ${i}"`),
      '  - text "… 5 more options"',
    ]);
  });

  it("never gives the value of a field the page masks as a secret", () => {
    document.body.innerHTML =
      '<textarea aria-label="Masked" style="-webkit-text-security: disc">sk-live-1</textarea>' +
      '<textarea aria-label="Clear" style="color: transparent">sk-live-2</textarea>' +
      '<input aria-label="Shown password" autocomplete="current-password" value="sk-live-3">' +
      '<input aria-label="Code" autocomplete="one-time-code" value="123456">' +
      '<input aria-label="Plain" value="visible">';
    // jsdom drops -webkit-text-security; a browser's computed style keeps it.
    const masked = document.querySelector('[aria-label="Masked"]');
    const computed = window.getComputedStyle.bind(window);
    const spy = vi.spyOn(window, "getComputedStyle").mockImplementation((element) => {
      const style = computed(element);
      if (element !== masked) return style;
      return new Proxy(style, {
        get: (target, key) =>
          key === "getPropertyValue"
            ? (name: string) =>
                name === "-webkit-text-security" ? "disc" : target.getPropertyValue(name)
            : Reflect.get(target, key, target),
      });
    });
    const tree = snapshot();
    spy.mockRestore();
    expect(tree).not.toMatch(/sk-live|123456/);
    expect(tree).toContain('- textbox "Masked" [ref=1]');
    expect(tree).toContain('- textbox "Plain" [value="visible"] [ref=5]');
  });

  it("names by what a referenced label shows, and by a deep label's whole text", () => {
    document.body.innerHTML =
      '<span id="pay">Checkout <span hidden>Cancel</span></span><button aria-labelledby="pay">Checkout</button>' +
      '<img id="logo" alt="Home"><a href="/" aria-labelledby="logo"></a>' +
      "<button>Delete <div><div><div><div><div>account</div></div></div></div></div></button>";
    // jsdom renders nothing: innerText leaves out what a browser wouldn't show.
    const pay = document.getElementById("pay")!;
    Object.defineProperty(pay, "innerText", { value: "Checkout" });
    const tree = snapshot();
    expect(tree).toContain('- button "Checkout" [ref=');
    expect(tree).toContain('- link "Home" [ref=');
    expect(tree).toContain('- button "Delete account" [ref=');
  });

  it("keeps a display: contents control's role and ref", () => {
    document.body.innerHTML = '<a href="/orders" style="display: contents"><span>Orders</span></a>';
    expect(snapshot()).toBe('- link "Orders" [ref=1]');
  });

  it("gives a field's whole value, not one cut at a name's length", () => {
    const routing = "x".repeat(110);
    document.body.innerHTML = `<input aria-label="Route" value="${routing}">`;
    expect(snapshot()).toBe(`- textbox "Route" [value="${routing}"] [ref=1]`);
  });

  it("names a link by its text however deep it sits, or by aria-labelledby", () => {
    document.body.innerHTML =
      '<nav><a href="/a"><div><div><div><div><div><span>Orders</span></div></div></div></div></div></a>' +
      '<span id="lbl">Account</span><a href="/b" aria-labelledby="lbl"></a></nav>';
    const tree = snapshot();
    expect(tree).toContain('- link "Orders" [ref=2]');
    expect(tree).toContain('- link "Account" [ref=3]');
  });

  it("names by text however deep it sits, but not text hidden from reading", () => {
    const deep = (text: string) => "<div>".repeat(8) + text + "</div>".repeat(8);
    document.body.innerHTML =
      `<ul><li>${deep("Burgers")}</li></ul>` +
      `<section aria-label="Menu"><table><tr><td>${deep("Fries")}<span aria-hidden="true">★</span>` +
      "<style>td{}</style><span hidden>secret</span></td></tr></table></section>";
    const tree = snapshot();
    expect(tree).toContain('- listitem "Burgers" [ref=');
    expect(tree).toContain('- cell "Fries" [ref=');
  });

  it("gives presentation-only boxes and empty live regions no line, but walks inside them", () => {
    document.body.innerHTML =
      '<div role="presentation"><button>Slide 1 of 3</button><button>Slide 2 of 3</button></div>' +
      '<ul role="none"><li role="none"><a href="/a">Deals</a></li></ul>' +
      '<div role="status"></div><div role="status"> </div><div role="status">3 items</div>';
    expect(snapshot()).toBe(
      [
        '- button "Slide 1 of 3" [ref=1]',
        '- button "Slide 2 of 3" [ref=2]',
        '- link "Deals" [ref=3]',
        '- status "3 items" [ref=4]',
      ].join("\n"),
    );
  });

  it("leaves out an unnamed image that a named control or region around it already says", () => {
    document.body.innerHTML =
      '<button aria-label="Double cheese, 12,50 €"><img src="a.png"><span>Double cheese</span></button>' +
      '<div role="img"></div>' +
      '<section aria-label="Photos"><div><img src="b.png"></div><img src="c.png" alt="Patio"></section>' +
      '<div role="list"><div role="listitem"><img src="d.png"></div></div>';
    expect(snapshot()).toBe(
      [
        '- button "Double cheese, 12,50 €" [ref=1]',
        "- img [ref=2]",
        '- region "Photos" [ref=3]',
        '  - image "Patio" [ref=4]',
        "- list [ref=5]",
        "  - listitem [ref=6]",
        "    - image [ref=7]",
      ].join("\n"),
    );
  });

  it("says what part of the page is on screen, and which lines are off it", () => {
    Object.defineProperty(window, "scrollY", { configurable: true, value: 900 });
    Object.defineProperty(document.documentElement, "scrollHeight", {
      configurable: true,
      value: 10430,
    });
    try {
      document.body.innerHTML =
        '<button data-y="-40">Top</button><button data-y="100">Here</button>' +
        `<button data-y="${window.innerHeight}">Next</button>` +
        `<button data-x="${window.innerWidth}" data-y="100">Slide 2</button>` +
        '<button data-x="-20" data-y="100">Slide 0</button>';
      expect(fullTree()).toBe(
        [
          `viewport: 900–${900 + window.innerHeight} of 10430px`,
          '- button "Top" [above] [ref=1]',
          '- button "Here" [ref=2]',
          '- button "Next" [below] [ref=3]',
          '- button "Slide 2" [right] [ref=4]',
          '- button "Slide 0" [left] [ref=5]',
        ].join("\n"),
      );
    } finally {
      Object.defineProperty(window, "scrollY", { configurable: true, value: 0 });
      Reflect.deleteProperty(document.documentElement, "scrollHeight");
    }
  });

  it("stops at its size, showing what's on screen first, and gives refs only to lines shown", () => {
    const item = (i: number, y: number) =>
      `<li data-y="${y}"><a href="/item/${i}" data-y="${y}">Item number ${i} on a long results page</a></li>`;
    // Enough results above the screen to pass the size several times over, then the ones on it.
    const count = 600;
    const above = Array.from({ length: count }, (_, i) => item(i, -100)).join("");
    document.body.innerHTML = `<ul data-y="-100">${above}${item(count, 100)}${item(count + 1, 200)}</ul>`;
    const tree = fullTree();
    expect(tree.length).toBeLessThan(24000 + 200);
    const lines = tree.split("\n");
    expect(lines.at(-1)).toMatch(/^… \d+ more$/);
    // What's on screen is shown, under its list.
    expect(tree).toContain(`- link "Item number ${count} on a long results page" [ref=`);
    expect(tree).toContain(`- link "Item number ${count + 1} on a long results page" [ref=`);
    expect(lines[1]).toMatch(/^- list .*\[above\] \[ref=1\]$/);
    const shown = lines.filter((line) => line.includes("[ref=")).length;
    const left = Number(lines.at(-1)!.match(/^… (\d+) more$/)![1]);
    // Every element is either shown or counted, and only those shown have refs.
    expect(shown + left).toBe(1 + 2 * (count + 2));
    // Most were left out: the size held.
    expect(left).toBeGreaterThan(count);
    const refs = (window as unknown as { __omni_refs__: Map<number, unknown> }).__omni_refs__;
    expect(refs.size).toBe(shown);
    expect(Math.max(...refs.keys())).toBe(shown);
  });

  it("lists visible text in its place, without a ref, and not again where a name says it", () => {
    document.body.innerHTML =
      "<main><h1>Echo</h1><div><p>You typed: hello</p></div>" +
      '<button>Send</button><a href="/x">More <b>details</b></a></main>';
    expect(snapshot()).toBe(
      [
        '- main "EchoYou typed: hello" [ref=1]',
        '  - heading "Echo" [ref=2]',
        '  - text "You typed: hello"',
        '  - button "Send" [ref=3]',
        '  - link "More details" [ref=4]',
      ].join("\n"),
    );
  });

  it("leaves out whitespace, hidden text and what fields hold", () => {
    document.body.innerHTML =
      '<p>   </p><p hidden>secret one</p><p aria-hidden="true">secret two</p>' +
      '<p style="display: none">secret three</p><p>shown</p>' +
      '<div style="display: contents; visibility: hidden">secret four</div>' +
      "<textarea>draft</textarea><select><option>Pick</option></select>";
    const tree = snapshot();
    expect(tree).toContain('- text "shown"');
    expect(tree).not.toMatch(/secret|text "draft"|text "Pick"/);
  });

  it("cuts a long run, and stops listing text past the budget with a last line", () => {
    const options = (select: number) =>
      Array.from({ length: 20 }, (_, i) => `<option>${select}-${i}`.padEnd(108, "o") + "</option>");
    // Selects ahead of the text, with more options than their own budget holds.
    document.body.innerHTML =
      [0, 1].map((i) => `<select aria-label="S${i}">${options(i).join("")}</select>`).join("") +
      `<p>${"a".repeat(300)}</p>` +
      Array.from(
        { length: 30 },
        (_, i) => `<p>${String(i).padStart(3, "0")}${"b".repeat(197)}</p>`,
      ).join("");
    const tree = snapshot();
    expect(tree).toContain(`- combobox "S1" [value="${"1-0".padEnd(100, "o")}"] [ref=2]`);
    const optionLines = tree.split("\n").filter((line) => line.startsWith("  - option "));
    expect(optionLines).toHaveLength(20);
    expect(optionLines.every((line) => line.includes('"0-'))).toBe(true);
    const texts = tree.split("\n").filter((line) => line.startsWith("- text "));
    expect(texts[0]).toBe(`- text "${"a".repeat(200)}…"`);
    expect(texts.at(-1)).toBe('- text "…truncated"');
    const listed = texts
      .slice(0, -1)
      .map((line) => JSON.parse(line.slice("- text ".length)).length);
    // The options took none of the page's text budget.
    expect(listed.reduce((sum, length) => sum + length, 0)).toBe(201 + 18 * 200);
    expect(texts.filter((line) => line.includes("truncated"))).toHaveLength(1);
  });

  it("gives the text budget to what's on screen first, keeping the tree in page order", () => {
    document.body.innerHTML =
      Array.from(
        { length: 25 },
        (_, i) => `<p data-y="-100">${String(i).padStart(3, "0")}${"o".repeat(197)}</p>`,
      ).join("") + "<p>Current answer</p>";
    const texts = snapshot()
      .split("\n")
      .filter((line) => line.startsWith("- text "));
    expect(texts).toContain('- text "Current answer"');
    expect(texts.at(-1)).toBe('- text "…truncated"');
    // Off-screen text that fits still comes first, in page order.
    expect(texts[0]).toMatch(/^- text "000o/);
    expect(texts.indexOf('- text "Current answer"')).toBe(texts.length - 2);
  });
});
