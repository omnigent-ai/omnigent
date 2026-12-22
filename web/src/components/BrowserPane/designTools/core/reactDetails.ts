// What a React page told the design tools about an element (pageReact/bridge.ts), checked,
// and how the design prompts say it. It comes from the page, so every field is untrusted:
// kept only with the right shape, control characters stripped and lengths clamped.
import { asPageDetails, clean, pageDetailLines, type PageDetails } from "./pageDetails";
import { quoted } from "./quotedText";

export interface ReactSource {
  file: string;
  line?: number;
  column?: number;
}

export interface ReactDetails {
  /** Component names, the nearest first. */
  components: string[];
  /** Where the element's own JSX is written. */
  source?: ReactSource;
  /** Where the nearest component is rendered. */
  componentSource?: ReactSource;
  /** Markup React didn't render itself: where its React-rendered container is written. */
  containerSource?: ReactSource;
  /** The nearest React key (list items have one); may be "". */
  key?: string;
  /** The key was longer than shown: `key` is its start. */
  keyCut?: true;
  /** Annotate can step out to a component further out. */
  enclosing?: true;
  /** The element is markup React didn't render (raw HTML, nodes other code added). */
  outsideReact?: true;
  /** What the page itself said about it (`window.omnigentPageDetails`). */
  page?: PageDetails;
}

const MAX_COMPONENTS = 8;
const NAME_MAX = 80;
const KEY_MAX = 200;
const FILE_MAX = 300;
const position = (value: unknown) =>
  typeof value === "number" && Number.isInteger(value) && value > 0 ? value : undefined;

function asSource(value: unknown): ReactSource | undefined {
  if (!value || typeof value !== "object") return undefined;
  const { file, line, column } = value as Record<string, unknown>;
  const name = clean(file, FILE_MAX);
  if (!name) return undefined;
  const at = position(line);
  const col = at === undefined ? undefined : position(column);
  return { file: name, ...(at !== undefined ? { line: at } : {}), ...(col ? { column: col } : {}) };
}

/** The bridge's reply, checked; null when it isn't one (or React knew nothing). */
export function asReactDetails(value: unknown): ReactDetails | null {
  if (!value || typeof value !== "object") return null;
  const raw = value as Record<string, unknown>;
  const components = Array.isArray(raw.components)
    ? raw.components
        .map((name) => clean(name, NAME_MAX))
        .filter(Boolean)
        .slice(0, MAX_COMPONENTS)
    : [];
  const source = asSource(raw.source);
  const componentSource = asSource(raw.componentSource);
  const containerSource = source ? undefined : asSource(raw.containerSource);
  // A key is kept as written (spaces matter); a long one is cut and said to be.
  const keyCut = typeof raw.key === "string" && raw.key.length > KEY_MAX;
  const cut = typeof raw.key === "string" ? raw.key.slice(0, KEY_MAX) : undefined;
  const key = keyCut && cut !== undefined && /[\uD800-\uDBFF]$/.test(cut) ? cut.slice(0, -1) : cut;
  const outsideReact = raw.outsideReact === true;
  const page = asPageDetails(raw.page);
  if (
    components.length === 0 &&
    !source &&
    !componentSource &&
    !containerSource &&
    key === undefined &&
    !outsideReact &&
    !page
  )
    return null;
  return {
    components,
    ...(source ? { source } : {}),
    ...(componentSource ? { componentSource } : {}),
    ...(containerSource ? { containerSource } : {}),
    ...(key !== undefined ? { key } : {}),
    ...(keyCut ? { keyCut: true as const } : {}),
    ...(raw.enclosing === true ? { enclosing: true as const } : {}),
    ...(outsideReact ? { outsideReact: true as const } : {}),
    ...(page ? { page } : {}),
  };
}

/** Said of a key that was cut: `" (starts)"`. */
const keyNote = (details: ReactDetails) => (details.keyCut ? " (starts)" : "");

/** `file:line:column`, as far as it's known. */
export function sourceText(source: ReactSource): string {
  return [source.file, source.line, source.column].filter((part) => part !== undefined).join(":");
}

/** `"OrderSummary" (in "Checkout" › "App")`: the nearest component and those around it, quoted. */
function componentText(components: readonly string[]): string {
  const [nearest, ...outer] = components.map(quoted);
  return outer.length > 0 ? `${nearest} (in ${outer.join(" › ")})` : (nearest ?? "");
}

/** Where, quoted: the path comes from the page, so it stays one value in the message. */
const placeText = (source: ReactSource) => quoted(sourceText(source));

/** The lines Annotate's prompt adds about a React element. */
export function reactPromptLines(details: ReactDetails): string[] {
  return [
    details.components.length > 0 ? `React component: ${componentText(details.components)}` : "",
    details.source ? `Source: ${placeText(details.source)}` : "",
    details.outsideReact || details.containerSource
      ? "Not rendered by React" +
        (details.containerSource
          ? `; inside the JSX at: ${placeText(details.containerSource)}`
          : "")
      : "",
    details.componentSource ? `Component used at: ${placeText(details.componentSource)}` : "",
    details.key !== undefined ? `React key${keyNote(details)}: ${quoted(details.key)}` : "",
    ...(details.page ? pageDetailLines(details.page) : []),
  ].filter(Boolean);
}
