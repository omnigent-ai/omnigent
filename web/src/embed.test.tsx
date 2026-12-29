import { readdirSync, readFileSync } from "node:fs";
import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { createPortal } from "react-dom";
import { useTheme } from "next-themes";
import { useResolvedThemeMode } from "./components/theme/useResolvedThemeMode";
import { MemoryRouter } from "react-router-dom";
import { transform } from "lightningcss";
import { parse, type AtRule, type Rule } from "postcss";
import { afterEach, describe, expect, it, vi } from "vitest";
import { scopeCss } from "../vite.embed.config";
import { OmnigentApp } from "./embed";
import { getEmbedRoot } from "./lib/host";
import { authenticatedFetch } from "./lib/identity";

// Exercise the embed's real providers and native detection without loading
// routed pages, editors, or terminals unrelated to the window chrome.
vi.mock("./App", () => ({
  default: function ThemeTestApp() {
    const { theme, setTheme } = useTheme();
    const resolved = useResolvedThemeMode();
    return (
      <div className="app-shell">
        <div className="electron-drag-strip" />
        <div className="sidebar-header-row" />
        <div className="traffic-light-clearance" />
        <div className="canvas-workspace" />
        <aside aria-label="Workspace" data-maximized="true">
          <div className="workspace-tab-strip" />
        </aside>
        <button type="button">Header action</button>
        <div data-workspace-maximized="true">
          <header className="chat-header">
            <button type="button">Covered header action</button>
          </header>
        </div>
        <output aria-label="App theme">
          {theme}:{resolved}
        </output>
        {["light", "dark", "system"].map((mode) => (
          <button type="button" key={mode} onClick={() => setTheme(mode)}>
            Select {mode}
          </button>
        ))}
      </div>
    );
  },
}));

// Keep the backend discovery pending: the root must be marked before it resolves.
const fetcher = () => new Promise<Response>(() => {});

const compiledCss = transform({
  filename: "index.css",
  code: readFileSync("src/index.css"),
  minify: true,
}).code.toString();
const css = parse(scopeCss(compiledCss));
function selectorFor(fragment: string): string {
  let selector = "";
  css.walkRules((rule) => {
    if (
      !selector &&
      rule.selector.includes("[data-electron-mac]") &&
      rule.selector.includes(fragment)
    ) {
      selector = rule.selector;
    }
  });
  expect(selector).not.toBe("");
  return selector;
}

afterEach(() => {
  cleanup();
  localStorage.clear();
  document.documentElement.className = "";
  document.documentElement.style.colorScheme = "";
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("macOS Electron embed", () => {
  it.each([
    ["macOS Electron", "Macintosh", true, true],
    ["macOS browser", "Macintosh", false, false],
    ["Windows Electron", "Windows NT 10.0", true, false],
  ])("scopes window chrome correctly in %s", (_name, platform, electron, expected) => {
    vi.spyOn(window.navigator, "userAgent", "get").mockReturnValue(`Mozilla/5.0 (${platform})`);
    vi.stubGlobal("omnigentDesktop", electron ? { kind: "electron" } : undefined);
    const { container, getByRole } = render(
      <MemoryRouter>
        <OmnigentApp fetcher={fetcher} />
      </MemoryRouter>,
    );
    const scope = container.querySelector(".omnigent-app")!;
    expect(scope.getAttribute("data-electron-mac")).toBe(expected ? "true" : null);
    expect(document.documentElement).not.toHaveAttribute("data-electron-mac");
    // Every desktop app keeps the desktop layout, so the marker isn't macOS-only.
    expect(scope.getAttribute("data-desktop-app")).toBe(electron ? "true" : null);
    expect(document.documentElement).not.toHaveAttribute("data-desktop-app");

    const keyboardScope = getEmbedRoot()!;
    expect(keyboardScope.getAttribute("tabindex")).toBe(electron ? null : "-1");
    if (!electron) {
      keyboardScope.focus();
      expect(document.activeElement).toBe(keyboardScope);
    }

    for (const className of [
      "electron-drag-strip",
      "sidebar-header-row",
      "traffic-light-clearance",
      "canvas-workspace",
      "workspace-tab-strip",
    ]) {
      const selector = selectorFor(`.${className}`);
      expect(selector).not.toContain(":has(");
      expect(scope.querySelector(`.${className}`)!.matches(selector), className).toBe(expected);
    }

    let smoothingSelector = "";
    css.walkDecls("-webkit-font-smoothing", (declaration) => {
      smoothingSelector = (declaration.parent as Rule).selector;
    });
    expect(smoothingSelector).not.toBe("");
    expect(scope.matches(smoothingSelector)).toBe(true);

    const controlsSelector = selectorFor(":is(");
    expect(controlsSelector).not.toContain(":has(");
    expect(getByRole("button", { name: "Header action" }).matches(controlsSelector)).toBe(expected);
    const covered = getByRole("button", { name: "Covered header action" });
    expect(covered.matches(controlsSelector)).toBe(false);
    render(createPortal(<div role="menu">Menu</div>, getEmbedRoot()!));
    expect(getByRole("menu").matches(controlsSelector)).toBe(expected);

    scope.querySelector(".app-shell")!.setAttribute("data-sidebar-open", "true");
    expect(
      scope.querySelector(".workspace-tab-strip")!.matches(selectorFor(".workspace-tab-strip")),
    ).toBe(false);
    const outside = document.createElement("button");
    document.body.appendChild(outside);
    expect(outside.matches(controlsSelector)).toBe(false);
    outside.remove();
  });
});

describe("embed color scheme", () => {
  // The scope root resolves its colors from the light tokens, so the portal root
  // re-applies them: overlays read dark-mode text, and the dark background still
  // shows where the iOS keyboard shrinks the app shell.
  it.each([
    ["dark", true],
    ["light", false],
  ])("re-applies the theme colors on the %s portal root", (_name, isDarkMode) => {
    render(
      <MemoryRouter>
        <OmnigentApp fetcher={fetcher} isDarkMode={isDarkMode} />
      </MemoryRouter>,
    );

    const portalRoot = getEmbedRoot()!;
    expect(portalRoot).toHaveClass("text-foreground");
    expect(portalRoot).toHaveClass("bg-background");
    expect(portalRoot.classList.contains("dark")).toBe(isDarkMode);
  });

  // Native embeds need both scoped styles and the app surface's stacking context.
  it("keeps the native embed restart notice inside the themed app scope", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("omnigentDesktop", { kind: "electron" });
    const error = new TypeError("Failed to fetch");
    const restartFetcher = async (input: RequestInfo | URL) => {
      if (String(input).includes("/v1/restart-probe")) throw error;
      return new Promise<Response>(() => {});
    };
    const { getByText } = render(
      <MemoryRouter>
        <OmnigentApp fetcher={restartFetcher} isDarkMode />
      </MemoryRouter>,
    );
    await act(async () => {
      await Promise.all(
        Array.from({ length: 3 }, () =>
          expect(authenticatedFetch("/v1/restart-probe")).rejects.toBe(error),
        ),
      );
    });
    const notice = getByText("Omnigent is restarting. Your session will resume shortly.");
    expect(notice.closest(".omnigent-app")).not.toBeNull();
    expect(getEmbedRoot()).toContainElement(notice);
  });
});

describe("embedded theme selection", () => {
  function app(isDarkMode: boolean) {
    return (
      <MemoryRouter>
        <OmnigentApp fetcher={fetcher} isDarkMode={isDarkMode} />
      </MemoryRouter>
    );
  }

  it("follows host changes until overridden and restores the stored choice", () => {
    const { getByRole, rerender, unmount } = render(app(true));
    expect(getByRole("status", { name: "App theme" })).toHaveTextContent("system:dark");
    rerender(app(false));
    expect(getEmbedRoot()).not.toHaveClass("dark");
    fireEvent.click(getByRole("button", { name: "Select dark" }));
    expect(getByRole("status", { name: "App theme" })).toHaveTextContent("dark:dark");
    expect(getEmbedRoot()).toHaveClass("dark");
    expect(localStorage.getItem("web-theme")).toBe("dark");
    unmount();

    const restored = render(app(false));
    expect(getEmbedRoot()).toHaveClass("dark");
    fireEvent.click(restored.getByRole("button", { name: "Select light" }));
    restored.rerender(app(true));
    expect(getEmbedRoot()).not.toHaveClass("dark");
    fireEvent.click(restored.getByRole("button", { name: "Select system" }));
    expect(getEmbedRoot()).toHaveClass("dark");
    expect(restored.getByRole("status", { name: "App theme" })).toHaveTextContent("system:dark");
  });

  it("keeps overrides inside the embed while the host document stays dark", () => {
    document.documentElement.className = "dark host-page";
    document.documentElement.style.colorScheme = "dark";
    const { getByRole } = render(app(true));
    fireEvent.click(getByRole("button", { name: "Select light" }));
    expect(getEmbedRoot()).not.toHaveClass("dark");
    expect(getEmbedRoot()).toHaveStyle({ colorScheme: "light" });
    expect(document.documentElement.className).toBe("dark host-page");
    expect(document.documentElement.style.colorScheme).toBe("dark");

    const selector = parse(scopeCss(".control:is(.dark *) { color: white; }")).nodes[0] as Rule;
    const control = getByRole("button", { name: "Select dark" });
    control.classList.add("control");
    expect(control.matches(selector.selector)).toBe(false);
    fireEvent.click(control);
    expect(control.matches(selector.selector)).toBe(true);
  });

  it("follows OS changes in Electron and syncs explicit choices to native chrome", () => {
    const setColorScheme = vi.fn();
    vi.stubGlobal("omnigentDesktop", { kind: "electron", setColorScheme });
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    const listeners = new Set<NonNullable<Parameters<MediaQueryList["addListener"]>[0]>>();
    let systemDark = true;
    vi.spyOn(window, "matchMedia").mockReturnValue({
      ...media,
      get matches() {
        return systemDark;
      },
      addListener: (listener) => {
        if (listener) listeners.add(listener);
      },
      removeListener: (listener) => {
        if (listener) listeners.delete(listener);
      },
    });
    const { getByRole, rerender } = render(app(false));
    expect(getByRole("status", { name: "App theme" })).toHaveTextContent("system:dark");
    expect(setColorScheme).toHaveBeenLastCalledWith("system");
    rerender(app(true));
    act(() => {
      systemDark = false;
      listeners.forEach((listener) =>
        listener.call(media, { matches: false } as MediaQueryListEvent),
      );
    });
    expect(getEmbedRoot()).not.toHaveClass("dark");
    fireEvent.click(getByRole("button", { name: "Select dark" }));
    expect(getEmbedRoot()).toHaveClass("dark");
    expect(setColorScheme).toHaveBeenLastCalledWith("dark");
    fireEvent.click(getByRole("button", { name: "Select system" }));
    expect(getEmbedRoot()).not.toHaveClass("dark");
    expect(setColorScheme).toHaveBeenLastCalledWith("system");
  });
});

describe("mobile app embed target scope", () => {
  it.each(["ios", "android", "electron", "browser"])(
    "contains portaled controls without marking the host in %s",
    (kind) => {
      vi.stubGlobal("omnigentNative", kind === "ios" || kind === "android" ? { kind } : undefined);
      vi.stubGlobal("omnigentDesktop", kind === "electron" ? { kind } : undefined);
      const { getByRole } = render(
        <MemoryRouter>
          <OmnigentApp fetcher={fetcher} />
        </MemoryRouter>,
      );
      const root = getEmbedRoot()!;
      render(createPortal(<button type="button">Portaled choice</button>, root));
      const expected = kind === "ios" || kind === "android";
      expect(
        getByRole("button", { name: "Portaled choice" }).closest('[data-mobile-app="true"]') !==
          null,
      ).toBe(expected);
      expect(
        getByRole("button", { name: "Header action" }).closest('[data-mobile-app="true"]') !== null,
      ).toBe(expected);
      expect(document.documentElement).not.toHaveAttribute("data-mobile-app");
    },
  );
});

describe("scopeCss New session home", () => {
  it("lets the centered home grid outrank the layout utilities on the same element", () => {
    // Scoping flattens Tailwind's layers, so only specificity decides against `.flex`.
    const home = parse(
      scopeCss(readFileSync("src/shell/newSessionHome/newSessionHome.css", "utf8")),
    );
    let centered = "";
    home.walkRules((rule) => {
      if (rule.selector.includes("new-session-home-content-centered")) {
        rule.walkDecls("display", (decl) => {
          if (decl.value === "grid") centered = rule.selector;
        });
      }
    });
    const utility = (parse(scopeCss(".flex { display: flex; }")).nodes[0] as Rule).selector;
    const classCount = (selector: string) => selector.match(/\.[\w-]+/g)?.length ?? 0;

    expect(centered).not.toBe("");
    expect(classCount(centered)).toBeGreaterThan(classCount(utility));
  });
});

describe("scopeCss highlight selectors", () => {
  function scopedSelectors(selector: string): string[] {
    return (parse(scopeCss(`${selector} { color: red; }`)).nodes[0] as Rule).selectors;
  }

  function highlightSelectors(pseudo: string): string[] {
    const found = new Set<string>();
    css.walkRules((rule) => {
      for (const selector of rule.selectors) if (selector.includes(pseudo)) found.add(selector);
    });
    return [...found].sort();
  }

  // The theme roots, the per-element rule for pages where highlight inheritance can't be relied
  // on, and for ::selection the blocks that set its tokens inline (terminal surfaces).
  function highlightRootForms(pseudo: string, markedBlocks = false): string[] {
    return [
      `.omnigent-app${pseudo}`,
      `.omnigent-app .dark${pseudo}`,
      ...(markedBlocks ? [`.omnigent-app [data-highlight-root]${pseudo}`] : []),
      `.omnigent-app:where([data-no-highlight-inheritance]) ${pseudo}`,
    ];
  }

  it("styles the app's highlights and ::selection on the highlight roots", () => {
    const names = [
      "diff-review-find-current",
      "md-preview-comment",
      "md-preview-comment-active",
      "md-preview-comment-pending",
      "md-preview-search",
      "md-preview-search-current",
    ];
    expect(highlightSelectors("::highlight(")).toEqual(
      names.flatMap((name) => highlightRootForms(`::highlight(${name})`)).sort(),
    );
    expect(highlightSelectors("::selection")).toEqual(
      [".omnigent-app ::selection", ...highlightRootForms("::selection", true)].sort(),
    );
  });

  it("keeps a per-element ::selection rule in the embed, so a page's tag rules don't win", () => {
    // A host's `strong::selection` (0,0,2) beats an inherited selection style, but not a rule
    // that matches the element itself at the old embed rule's specificity, (0,1,1).
    const specificity = (selector: string) => {
      const bare = selector.replace(/:where\([^)]*\)/g, "");
      return [
        (bare.match(/#[\w-]+/g) ?? []).length,
        (bare.match(/\.[\w-]+|\[[^\]]*\]|(?<!:):(?!:)[\w-]+/g) ?? []).length,
        (bare.match(/(?:^|[\s>+~])[a-z][\w-]*|::[\w-]+/g) ?? []).length,
      ];
    };
    const atLeastOldRule = ([ids, classes, types]: number[]) =>
      ids > 0 || classes > 1 || (classes === 1 && types >= 1);
    const { container } = render(
      <div className="omnigent-app">
        <p>
          <strong>bold</strong>
        </p>
      </div>,
    );
    const strong = container.querySelector("strong")!;
    const perElement = highlightSelectors("::selection").filter(
      (selector) =>
        strong.matches(selector.replace(/::selection$/, "").replace(/\s$/, " *")) &&
        atLeastOldRule(specificity(selector)),
    );
    expect(perElement).toEqual([".omnigent-app ::selection"]);
  });

  it("makes every element that sets a token those rules read a highlight root", () => {
    // Descendants inherit highlight styles from the nearest element these rules match, so an
    // element that sets one of their tokens must match them itself.
    const read = new Map<string, Set<string>>();
    const marked = new Set<string>();
    css.walkRules((rule) => {
      if (!rule.selectors.some((selector) => /::(?:highlight\(|selection)/.test(selector))) return;
      if (rule.selectors.some((selector) => selector.includes("[data-highlight-root]")))
        marked.add(rule.selector);
      rule.walkDecls((declaration) => {
        for (const [, token] of declaration.value.matchAll(/var\((--[\w-]+)/g))
          read.set(token, (read.get(token) ?? new Set()).add(rule.selector));
      });
    });
    const tokens = [...read.keys()].sort();
    expect(tokens).toEqual([
      "--primary",
      "--selection-background",
      "--selection-foreground",
      "--warning",
    ]);

    // Stylesheets may set them only on the theme roots (Tailwind emits `@theme` on :root).
    const isThemeRoot = (selector: string) =>
      /^(?::root|html|\.dark)(?![\w-])/.test(selector) &&
      !/[\s>+~]/.test(selector.replace(/\([^)]*\)|\[[^\]]*\]/g, ""));
    const sources = readdirSync("src", { recursive: true, encoding: "utf8" })
      .map((file) => file.replaceAll("\\", "/"))
      .filter((file) => !/\.(?:test|stories)\./.test(file));
    const misplaced: string[] = [];
    for (const file of sources.filter((source) => source.endsWith(".css"))) {
      parse(readFileSync(`src/${file}`, "utf8")).walkDecls((declaration) => {
        if (!read.has(declaration.prop)) return;
        const parent = declaration.parent;
        const selectors =
          parent?.type === "rule"
            ? (parent as Rule).selectors
            : [(parent as AtRule).name === "theme" ? ":root" : `@${(parent as AtRule).name}`];
        for (const selector of selectors)
          if (!isThemeRoot(selector))
            misplaced.push(`${file}: ${selector} { ${declaration.prop} }`);
      });
    }
    // Script may set them only as an inline style through terminalSurfaceProps(), which also marks
    // the block [data-highlight-root]; every rule reading a token set that way must match the mark.
    // Only literal names are seen; the setters that build a name at runtime set layout properties.
    const names = tokens.join("|");
    const stylesheetText = new RegExp(`(?<!["'\`\\w-])(?:${names})\\s*:`);
    const inlineStyle = new RegExp(
      `(?:setProperty\\(\\s*["'\`](${names})["'\`]|["'\`](${names})["'\`]\\s*:)`,
      "g",
    );
    const inlineTokens = new Set<string>();
    for (const file of sources.filter((source) => /\.[cm]?[jt]sx?$/.test(source))) {
      readFileSync(`src/${file}`, "utf8")
        .split("\n")
        .forEach((line, index) => {
          if (stylesheetText.test(line)) misplaced.push(`${file}:${index + 1}: ${line.trim()}`);
          for (const [, property, key] of line.matchAll(inlineStyle)) {
            if (file !== "lib/terminalPalette.ts")
              misplaced.push(`${file}:${index + 1}: sets ${property ?? key} without the mark`);
            inlineTokens.add(property ?? key);
          }
        });
    }
    expect(misplaced).toEqual([]);
    expect([...inlineTokens].sort()).toEqual(["--selection-background", "--selection-foreground"]);
    const unmarked = [...inlineTokens].flatMap((token) =>
      [...(read.get(token) ?? [])]
        .filter((selector) => !marked.has(selector))
        .map((selector) => `${selector}: ${token}`),
    );
    expect(unmarked).toEqual([]);
  });

  it("marks the scope root where highlight inheritance is missing", () => {
    // jsdom has no highlight inheritance, so the scope root opts into the per-element rules.
    const { container } = render(
      <MemoryRouter>
        <OmnigentApp fetcher={fetcher} />
      </MemoryRouter>,
    );
    expect(container.querySelector(".omnigent-app")).toHaveAttribute(
      "data-no-highlight-inheritance",
      "true",
    );
    expect(document.documentElement).not.toHaveAttribute("data-no-highlight-inheritance");
  });

  it("keeps other highlight names and ::selection scoped to the embed", () => {
    expect(scopedSelectors("::highlight(host-search)")).toEqual([
      ".omnigent-app ::highlight(host-search)",
    ]);
    expect(scopedSelectors("::selection")).toEqual([".omnigent-app ::selection"]);
  });
});
