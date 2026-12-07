import { afterEach, describe, expect, it } from "vitest";

import { closingDialogFocus, isBehindOpenLayer, isInFocusOwningLayer } from "./automaticFocus";

afterEach(() => {
  document.body.innerHTML = "";
});

function element(html: string, selector: string): HTMLElement {
  document.body.insertAdjacentHTML("beforeend", html);
  return document.querySelector<HTMLElement>(selector)!;
}

describe("isBehindOpenLayer", () => {
  it("is false with no open layer, and for an element inside the open one", () => {
    const button = element('<button id="outside">Outside</button>', "#outside");
    expect(isBehindOpenLayer(button)).toBe(false);
    const inside = element(
      '<div role="dialog" data-state="open"><input id="inside" /></div>',
      "#inside",
    );
    expect(isBehindOpenLayer(inside)).toBe(false);
    expect(isBehindOpenLayer(button)).toBe(true);
  });

  it("lets the top of two portaled dialogs take focus, and blocks the one below", () => {
    const lower = element(
      '<div role="dialog" data-state="open"><button id="in-lower">Lower</button></div>',
      "#in-lower",
    );
    const upper = element(
      '<div role="dialog" data-state="open"><button id="in-upper">Upper</button></div>',
      "#in-upper",
    );
    expect(isBehindOpenLayer(upper)).toBe(false);
    expect(isBehindOpenLayer(lower)).toBe(true);
  });

  it("ignores a layer that is closing", () => {
    const button = element('<button id="outside">Outside</button>', "#outside");
    element('<div role="menu" data-state="closed"></div>', "[role=menu]");
    expect(isBehindOpenLayer(button)).toBe(false);
  });
});

describe("isInFocusOwningLayer", () => {
  it("holds inside an open dialog, alert or menu, and not on the page or in a closing layer", () => {
    expect(isInFocusOwningLayer(element('<button id="page">Page</button>', "#page"))).toBe(false);
    for (const role of ["dialog", "alertdialog", "menu"]) {
      const inside = element(
        `<div role="${role}" data-state="open"><input id="in-${role}" /></div>`,
        `#in-${role}`,
      );
      expect(isInFocusOwningLayer(inside)).toBe(true);
    }
    const closing = element(
      '<div role="dialog" data-state="closed"><input id="in-closing" /></div>',
      "#in-closing",
    );
    expect(isInFocusOwningLayer(closing)).toBe(false);
  });

  it("holds in a picker's list a layer opened, and not in a list laid out on the page", () => {
    const popper = element(
      '<div data-radix-popper-content-wrapper><div role="listbox"><div role="option" id="in-popper"></div></div></div>',
      "#in-popper",
    );
    expect(isInFocusOwningLayer(popper)).toBe(true);
    // A Select's list portals on its own, named by its expanded trigger while it's open.
    const trigger = element(
      '<button id="trigger" role="combobox" aria-expanded="true" aria-controls="select-list"></button>',
      "#trigger",
    );
    const option = element(
      '<div role="listbox" id="select-list"><div role="option" id="in-select"></div></div>',
      "#in-select",
    );
    expect(isInFocusOwningLayer(option)).toBe(true);
    trigger.setAttribute("aria-expanded", "false");
    expect(isInFocusOwningLayer(option)).toBe(false);
    const onPage = element(
      '<div role="listbox" id="page-list"><div role="option" id="in-page" tabindex="0"></div></div>',
      "#in-page",
    );
    expect(isInFocusOwningLayer(onPage)).toBe(false);
  });
});

describe("closingDialogFocus", () => {
  const PICKER = "[data-picker]";

  it("returns focus to the opener while focus is still in a closing picker, or on the page", () => {
    const opener = element('<textarea id="opener"></textarea>', "#opener");
    const query = element('<div data-picker><input id="query" /></div>', "#query");
    query.focus();
    expect(closingDialogFocus(opener, PICKER)).toEqual({ movedOn: false, restore: opener });
    query.blur();
    expect(closingDialogFocus(opener, PICKER)).toEqual({ movedOn: false, restore: opener });
  });

  it("leaves focus that something moved out of every picker where it is", () => {
    const opener = element('<textarea id="opener"></textarea>', "#opener");
    const elsewhere = element('<button id="elsewhere">Elsewhere</button>', "#elsewhere");
    elsewhere.focus();
    expect(closingDialogFocus(opener, PICKER).movedOn).toBe(true);
  });

  it("restores nothing to an opener that left the page or sits behind an open layer", () => {
    const opener = element('<textarea id="opener"></textarea>', "#opener");
    element('<div role="dialog" data-state="open"><button id="in">In</button></div>', "#in");
    expect(closingDialogFocus(opener, PICKER).restore).toBeNull();
    document.body.innerHTML = "";
    expect(closingDialogFocus(opener, PICKER).restore).toBeNull();
    expect(closingDialogFocus(null, PICKER)).toEqual({ movedOn: false, restore: null });
  });
});
