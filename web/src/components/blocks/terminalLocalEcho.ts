import type { IDisposable, Terminal } from "@xterm/xterm";

// Echoes slower than this are worth predicting, as in VS Code's terminal typeahead.
export const LOCAL_ECHO_LATENCY_MS = 30;
const MIN_EXPIRY_MS = 1500;
const MAX_EXPIRY_MS = 5000;

interface Prediction {
  x: number;
  /** Absolute buffer row. */
  row: number;
  char: string;
  /** The cell's text when the key was sent, with a blank as a space. */
  original: string;
  sentAt: number;
  shown: boolean;
}

interface ThemeColors {
  background?: { css: string };
  foreground?: { css: string };
  ansi?: { css: string }[];
}

interface TerminalThemeCore {
  _core?: { _themeService?: { colors?: ThemeColors } };
}

/**
 * Draws typed characters over a terminal's cells, outside its buffer, until a slow connection
 * echoes them. Prediction starts after an echo that took {@link LOCAL_ECHO_LATENCY_MS} or longer
 * and stops on other input, or on output that moves the cursor or changes the text before it.
 */
export class TerminalLocalEcho {
  private readonly term: Terminal;
  private readonly now: () => number;
  private readonly overlay: HTMLDivElement;
  private readonly subscriptions: IDisposable[];
  private pending: Prediction[] = [];
  private confident = false;
  /** Echoes of keys sent before other input cannot vouch for the connection. */
  private holding = false;
  private latency = 0;
  private expiry: number | undefined;
  /** Where typed keys start or were last echoed to, with the text before that column. */
  private line: { x: number; row: number; text: string } | null = null;

  constructor(term: Terminal, now: () => number = () => performance.now()) {
    this.term = term;
    this.now = now;
    this.overlay = document.createElement("div");
    this.overlay.setAttribute("aria-hidden", "true");
    this.overlay.className = "terminal-local-echo";
    this.overlay.style.cssText =
      "position:absolute;inset:0;overflow:hidden;pointer-events:none;z-index:1";
    term.element?.querySelector(".xterm-screen")?.appendChild(this.overlay);
    this.subscriptions = [
      term.onWriteParsed(() => this.reconcile()),
      term.onScroll(() => this.render()),
      term.onResize(() => this.reset()),
      term.buffer.onBufferChange(() => this.reset()),
      term.parser.registerCsiHandler({ final: "m" }, (params) => {
        if (concealsText(params)) this.reset();
        return false;
      }),
    ];
  }

  /** Record input sent to the pane program, predicting a single printable key. */
  onInput(data: string): void {
    const code = data.length === 1 ? data.charCodeAt(0) : -1;
    if (code < 0x20 || code > 0x7e) {
      this.confident = false;
      this.holding = this.pending.length > 0;
      return;
    }
    const position = this.nextPosition();
    if (position === null) return;
    if (this.pending.length === 0) this.line = this.lineAt(position);
    this.pending.push({
      ...position,
      char: data,
      original: this.cellText(position.x, position.row),
      sentAt: this.now(),
      shown: this.confident,
    });
    if (this.pending.length === 1) this.armExpiry();
    this.render();
  }

  dispose(): void {
    window.clearTimeout(this.expiry);
    for (const subscription of this.subscriptions) subscription.dispose();
    this.overlay.remove();
  }

  private nextPosition(): { x: number; row: number } | null {
    const buffer = this.term.buffer.active;
    const last = this.pending.at(-1);
    const x = last ? last.x + 1 : buffer.cursorX;
    const row = last ? last.row : buffer.baseY + buffer.cursorY;
    if (x >= this.term.cols || buffer.viewportY !== buffer.baseY) return null;
    return { x, row };
  }

  private cellText(x: number, row: number): string {
    return this.term.buffer.active.getLine(row)?.getCell(x)?.getChars() || " ";
  }

  private lineAt(position: { x: number; row: number }): { x: number; row: number; text: string } {
    const text = this.term.buffer.active
      .getLine(position.row)
      ?.translateToString(false, 0, position.x);
    return { ...position, text: text ?? "" };
  }

  /** Whether *position* and the text before it are unchanged since {@link line} was taken. */
  private isLine(position: { x: number; row: number }): boolean {
    const { line } = this;
    if (line?.x !== position.x || line.row !== position.row) return false;
    return this.lineAt(position).text === line.text;
  }

  private reconcile(): void {
    const buffer = this.term.buffer.active;
    const cursor = { x: buffer.cursorX, row: buffer.baseY + buffer.cursorY };
    const head = this.pending.at(0);
    if (!head) {
      // Output that moves the cursor or rewrites the prompt may start one that does not echo.
      if (this.confident && !this.isLine(cursor)) this.confident = false;
      return;
    }
    const echoed = cursor.x - head.x;
    if (
      cursor.row !== head.row ||
      echoed < 0 ||
      echoed > this.pending.length ||
      !this.isLine(head)
    ) {
      return this.reset();
    }
    const settled = this.pending.every((prediction, index) => {
      const cell = buffer.getLine(prediction.row)?.getCell(prediction.x);
      const text = cell?.getChars() || " ";
      if (index < echoed) return text === prediction.char && !cell?.isInvisible();
      return text === prediction.original || text === prediction.char;
    });
    if (!settled) return this.reset();
    for (const prediction of this.pending.splice(0, echoed)) {
      if (!this.holding && prediction.original !== prediction.char) {
        this.sample(this.now() - prediction.sentAt);
      }
    }
    this.line = this.lineAt(cursor);
    if (this.pending.length === 0) {
      this.holding = false;
      window.clearTimeout(this.expiry);
    } else {
      this.armExpiry();
    }
    this.render();
  }

  private sample(latency: number): void {
    this.latency = latency;
    this.confident = latency >= LOCAL_ECHO_LATENCY_MS;
    if (this.confident) for (const prediction of this.pending) prediction.shown = true;
  }

  private armExpiry(): void {
    window.clearTimeout(this.expiry);
    const head = this.pending.at(0);
    if (!head) return;
    const timeout = Math.min(Math.max(3 * this.latency, MIN_EXPIRY_MS), MAX_EXPIRY_MS);
    this.expiry = window.setTimeout(() => this.reset(), head.sentAt + timeout - this.now());
  }

  private reset(): void {
    window.clearTimeout(this.expiry);
    this.pending = [];
    this.confident = false;
    this.holding = false;
    this.line = null;
    this.render();
  }

  private render(): void {
    const shown = this.pending.filter((prediction) => prediction.shown);
    if (shown.length === 0) {
      this.overlay.replaceChildren();
      return;
    }
    const { cols, rows, options } = this.term;
    const buffer = this.term.buffer.active;
    const screen = this.overlay.parentElement;
    const cellWidth = (screen?.clientWidth ?? 0) / cols;
    const cellHeight = (screen?.clientHeight ?? 0) / rows;
    // eslint-disable-next-line no-underscore-dangle
    const colors = (this.term as unknown as TerminalThemeCore)._core?._themeService?.colors;
    const foreground = colors?.foreground?.css ?? options.theme?.foreground ?? "";
    const cells = shown.flatMap((prediction) => {
      const top = prediction.row - buffer.viewportY;
      if (top < 0 || top >= rows) return [];
      const cell = document.createElement("span");
      cell.textContent = prediction.char;
      Object.assign(cell.style, {
        position: "absolute",
        left: `${prediction.x * cellWidth}px`,
        top: `${top * cellHeight}px`,
        width: `${cellWidth}px`,
        height: `${cellHeight}px`,
        lineHeight: `${cellHeight}px`,
        textAlign: "center",
        whiteSpace: "pre",
        fontFamily: options.fontFamily ?? "",
        fontSize: `${options.fontSize ?? 15}px`,
        fontWeight: String(options.fontWeight ?? "normal"),
        color: foreground,
        background: this.background(prediction, colors),
      });
      return [cell];
    });
    this.overlay.replaceChildren(...cells);
  }

  /** The cell's own background, ignoring inverse so a TUI's drawn cursor block reads as blank. */
  private background(prediction: Prediction, colors: ThemeColors | undefined): string {
    const cell = this.term.buffer.active.getLine(prediction.row)?.getCell(prediction.x);
    if (cell?.isBgRGB()) return `#${cell.getBgColor().toString(16).padStart(6, "0")}`;
    const palette = cell?.isBgPalette() ? colors?.ansi?.[cell.getBgColor()]?.css : undefined;
    return palette ?? colors?.background?.css ?? this.term.options.theme?.background ?? "";
  }
}

/** Whether an SGR sequence turns on concealed text, skipping extended colour arguments. */
function concealsText(params: (number | number[])[]): boolean {
  for (let index = 0; index < params.length; index++) {
    const param = params[index];
    if (param === 8) return true;
    if (param === 38 || param === 48 || param === 58) {
      const mode = params[index + 1];
      if (mode === 5) index += 2;
      else if (mode === 2) index += 4;
    }
  }
  return false;
}
