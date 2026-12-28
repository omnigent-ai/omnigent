// Guards when the terminal draws typed keys ahead of their echo, and when it must not.
import { Terminal } from "@xterm/xterm";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TerminalLocalEcho } from "./terminalLocalEcho";

const CELL_PX = 10;

describe("TerminalLocalEcho", () => {
  let cleanup: () => void = () => {};

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  function setup({ cols = 20, rows = 5 } = {}) {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const term = new Terminal({
      cols,
      rows,
      allowProposedApi: true,
      theme: { background: "#101010", foreground: "#e0e0e0", blue: "#3050f0" },
    });
    term.open(container);
    const screen = container.querySelector(".xterm-screen")!;
    Object.defineProperty(screen, "clientWidth", { value: cols * CELL_PX });
    Object.defineProperty(screen, "clientHeight", { value: rows * CELL_PX });
    const clock = { now: 0 };
    const echo = new TerminalLocalEcho(term, () => clock.now);
    cleanup = () => {
      echo.dispose();
      term.dispose();
      container.remove();
    };
    const write = (data: string) =>
      new Promise<void>((resolve) => {
        term.write(data, resolve);
      });
    const type = (keys: string) => {
      for (const key of keys) echo.onInput(key);
    };
    // Each drawn key as [char, column, screen row].
    const drawn = () =>
      Array.from(container.querySelectorAll<HTMLElement>(".terminal-local-echo span")).map(
        (cell) => [
          cell.textContent,
          parseFloat(cell.style.left) / CELL_PX,
          parseFloat(cell.style.top) / CELL_PX,
        ],
      );
    const slowEcho = async (key: string) => {
      type(key);
      clock.now += 100;
      await write(key);
    };
    return { term, echo, container, clock, write, type, drawn, slowEcho };
  }

  it("draws typed keys at the cursor once an echo was slow, until the screen shows each", async () => {
    const { clock, write, type, drawn } = setup();
    await write("1\r\n2\r\n3\r\n4\r\n5\r\n$ ");
    type("a");
    expect(drawn()).toEqual([]);
    clock.now += 100;
    await write("a");

    type("bc");
    expect(drawn()).toEqual([
      ["b", 3, 4],
      ["c", 4, 4],
    ]);
    await write("b");
    expect(drawn()).toEqual([["c", 4, 4]]);
    await write("c");
    expect(drawn()).toEqual([]);
  });

  it("draws nothing while echoes arrive within the latency threshold", async () => {
    const { clock, write, type, drawn } = setup();
    type("a");
    clock.now += 5;
    await write("a");
    type("b");
    expect(drawn()).toEqual([]);
  });

  it("follows a TUI that redraws its input box and parks a hidden cursor at the caret", async () => {
    const { container, clock, write, type, drawn } = setup();
    await write("\x1b[?1049h\x1b[?25l\x1b[3;1H> \x1b[7m \x1b[27m\x1b[3;3H");
    type("h");
    clock.now += 200;
    // Claude Code restates its terminal modes before each echo.
    await write("\x1b(B\x0f\x1b[?2004h\x1b[<u\x1b[>5u\x1b[>4;2m");
    await write("\x1b[H\r\x1b[2C\x1b[2Bh\x1b[7m \x1b[27m\x1b[5;1H\x1b[3;4H");

    type("i");
    expect(drawn()).toEqual([["i", 3, 2]]);
    const cell = container.querySelector<HTMLElement>(".terminal-local-echo span")!;
    expect(cell.style.color).toBe("rgb(224, 224, 224)");
    expect(cell.style.background).toBe("rgb(16, 16, 16)");
    await write("\x1b[H\r\x1b[3C\x1b[2Bi\x1b[7m \x1b[27m\x1b[3;5H");
    expect(drawn()).toEqual([]);
  });

  it("waits for a space's own echo before passing it over a blank cell", async () => {
    const { write, type, drawn, slowEcho } = setup();
    await slowEcho("a");
    type("b c");
    await write("b");
    expect(drawn()).toEqual([
      [" ", 2, 0],
      ["c", 3, 0],
    ]);
    await write(" ");
    expect(drawn()).toEqual([["c", 3, 0]]);
    await write("c");
    expect(drawn()).toEqual([]);
  });

  it("keeps drawn keys through other input but predicts no more until another slow echo", async () => {
    const { clock, write, type, drawn, slowEcho } = setup();
    await slowEcho("a");
    type("b\rc");
    expect(drawn()).toEqual([["b", 1, 0]]);
    await write("b\r\n$ ");
    expect(drawn()).toEqual([]);

    type("d");
    expect(drawn()).toEqual([]);
    clock.now += 100;
    await write("d");
    type("e");
    expect(drawn()).toEqual([["e", 3, 1]]);
  });

  it("never draws a password typed after a command whose echo arrives after Enter", async () => {
    vi.useFakeTimers();
    const { term, echo, clock, drawn } = setup();
    const write = async (data: string) => {
      term.write(data);
      await vi.advanceTimersByTimeAsync(0);
    };
    const type = (keys: string) => {
      for (const key of keys) echo.onInput(key);
    };
    type("s");
    clock.now += 100;
    await write("s");
    type("udo\r");
    expect(drawn()).toHaveLength(3);
    clock.now += 100;
    await write("udo\r\nPassword: ");
    type("secret");
    expect(drawn()).toEqual([]);
    clock.now += 5000;
    await vi.advanceTimersByTimeAsync(5000);
    type("x");
    expect(drawn()).toEqual([]);
  });

  it.each([
    ["shows another character under the cursor", "z\b"],
    ["shows another character under a later prediction", "\x1b[3Gz\x1b[2G"],
    ["echoes the keys with the cursor further on", "bc!"],
    ["rewrites the line before the keys", "\r>"],
    ["moves the cursor elsewhere", "\x1b[3;1H"],
    ["resizes", null],
  ])("drops every prediction when the screen %s", async (_case, output) => {
    const { term, clock, write, type, drawn, slowEcho } = setup();
    await slowEcho("a");
    type("bc");
    expect(drawn()).toHaveLength(2);
    clock.now += 100;
    if (output === null) term.resize(30, 5);
    else await write(output);
    expect(drawn()).toEqual([]);
    type("d");
    expect(drawn()).toEqual([]);
  });

  it.each([
    ["output moves the cursor from an unechoed key to a prompt", "", "accepted\r\nPassword: ", ""],
    ["output moves the cursor on after an echo", "", "a", "\r\nPassword: "],
    ["output rewrites the prompt in place after an echo", "", "a", "\rAPI key: "],
    ["the echo is concealed", "\x1b[8m", "a", ""],
    ["concealment starts after an echo", "", "a", "\x1b[8m"],
  ])("never draws a key once %s", async (_case, style, reply, later) => {
    const { clock, write, type, drawn } = setup({ cols: 40 });
    await write(`Select: ${style}`);
    type("a");
    clock.now += 100;
    await write(reply);
    await write(later);
    type("x");
    expect(drawn()).toEqual([]);
  });

  it("keeps predicting through colour changes and paints over the cell's palette background", async () => {
    const { container, write, type, drawn, slowEcho } = setup();
    await slowEcho("a");
    await write("\x1b[38;5;8;44m \x1b[D");
    type("b");
    expect(drawn()).toEqual([["b", 1, 0]]);
    const cell = container.querySelector<HTMLElement>(".terminal-local-echo span")!;
    expect(cell.style.background).toBe("rgb(48, 80, 240)");
  });

  it("drops predictions that are not echoed in time", async () => {
    const { clock, type, drawn, slowEcho } = setup();
    await slowEcho("a");
    vi.useFakeTimers();
    type("b");
    await vi.advanceTimersByTimeAsync(1499);
    expect(drawn()).toEqual([["b", 1, 0]]);
    clock.now += 1500;
    await vi.advanceTimersByTimeAsync(1);
    expect(drawn()).toEqual([]);
  });

  it("predicts up to the last column and confirms the key that leaves the cursor wrapping", async () => {
    const { write, type, drawn, slowEcho } = setup({ cols: 10 });
    await write("$ ".padEnd(7));
    await slowEcho("a");
    type("bcd");
    expect(drawn()).toEqual([
      ["b", 8, 0],
      ["c", 9, 0],
    ]);
    await write("bc");
    expect(drawn()).toEqual([]);
  });

  it("removes its overlay on dispose", () => {
    const { echo, container } = setup();
    echo.dispose();
    expect(container.querySelector(".terminal-local-echo")).toBeNull();
  });
});
