# Design kit

Every space frame has the Omnigent design kit: tokens (custom properties) and components (classes).
Nothing in the kit changes a page until the page uses it. Put `class="omni-page"` on `<body>` for the
app's type, background and text colour, then use the classes below. Tokens work anywhere in the
page's styles: `color: var(--omni-text)`.

The values follow the viewer's light or dark scheme and the app's palette, and they update live
when the viewer changes them. Read colours from tokens; do not copy them into the page.

A page can override any token in its own `:root` rule. Keep the contrast rules below when you do.

## Tokens

| Token | Meaning | Text it may carry |
| --- | --- | --- |
| `--omni-bg` | Page background | `--omni-text`, `--omni-text-muted`, `--omni-link`, `--omni-danger` |
| `--omni-surface` | Card and list background | `--omni-text`, `--omni-text-muted`, `--omni-link`, `--omni-danger` |
| `--omni-surface-inset` | Chips and badges | `--omni-text` only |
| `--omni-hover` | Hovered row or button | `--omni-text` only |
| `--omni-text` | Body text | (the default) |
| `--omni-text-muted` | Secondary text | `--omni-bg` and `--omni-surface` only |
| `--omni-link` | Links | `--omni-bg` and `--omni-surface` |
| `--omni-danger` | Errors and destructive actions | `--omni-bg` and `--omni-surface`; or the fill of a danger button |
| `--omni-on-danger` | Text on the danger fill | `--omni-danger` only |
| `--omni-action` | Fill of the primary button | `--omni-on-action` only |
| `--omni-on-action` | Text on the primary fill | `--omni-action` only |
| `--omni-accent` | Brand accent for marks and fills | not text |
| `--omni-ring` | Focus outline | not text |
| `--omni-border` | Dividers and card edges | not text (decorative) |
| `--omni-input-border` | Control edges, 3:1 against the page | not text |
| `--omni-success`, `--omni-warning`, `--omni-info` | Status dots | not text; a label says the status |
| `--omni-radius` | Corner radius | not text |
| `--omni-font`, `--omni-ui-font-size` | Font family and base size (used by `.omni-page`) | not text |
| `--omni-scheme` | `light` or `dark`; sets `color-scheme` for `.omni-page` | not text |

In the default palette, every text and surface pair in the table meets WCAG AA (4.5:1 for text, 3:1 for
edges) in both schemes. Other built-in palettes use their own colours, and some pairs fall below AA in
them, such as danger text or secondary text on a surface. Check the pair if a page relies on it.

## Components

Each class works with `class` on any element. Put the `aria-` and `role` attributes shown on the
element itself.

- `.omni-page` on `<body>`: padding, base type, background and text colour.
- `.omni-stack` (a column with gaps) and `.omni-cluster` (a wrapping row with gaps): layout.
- `.omni-title` and `.omni-subtle`: a heading and a secondary line.
- `.omni-link`: a text link (the page cannot navigate; use `client.navigation`).
- `.omni-card`: a bordered surface.
- `.omni-list` with `.omni-row` children, each with `.omni-row__main` for its text and `.omni-row__end`
  for its controls. A row shows a hover state.
- `.omni-empty`: the empty state of a list.
- `.omni-badge`, with `.omni-badge--success`, `.omni-badge--warning`, `.omni-badge--danger` or
  `.omni-badge--info`: a label with a dot.
- `.omni-button`, with `.omni-button--primary`, `.omni-button--secondary` or `.omni-button--danger`.
  It has a focus ring.
  Disabled controls use the `disabled` attribute (the SDK sets it on controls it blocks, along with
  `aria-disabled="true"`).
- `.omni-input` and `.omni-textarea`: fields. Add `aria-invalid="true"` to a field with an error.
- `.omni-error`: an inline error line. Use `role="alert"` so the viewer hears it.
- `.omni-working`: a pending row, for example beside an item being added or an action running. Use
  `role="status"`, and put a `.omni-spinner` (decorative, `aria-hidden="true"`) in it.

## States

- Pending: a button with `aria-busy="true"` and `disabled` gets a spinner. A row or item being saved
  shows `.omni-working` until the call returns, then its record.
- Failed: show `.omni-error` next to the item, with a retry button.
- Disabled: `disabled` on the control. Do not hide it.
- Motion: spinners and transitions run only when the viewer has not asked for reduced motion.

## Example

```html
<body class="omni-page">
  <div class="omni-stack">
    <h1 class="omni-title">Ideas</h1>
    <ul class="omni-list">
      <li class="omni-row">
        <span class="omni-row__main">Faster feedback</span>
        <span class="omni-row__end"><span class="omni-badge omni-badge--success">Open</span></span>
      </li>
    </ul>
    <p class="omni-working" role="status" hidden><span class="omni-spinner" aria-hidden="true"></span>Adding…</p>
    <p class="omni-error" role="alert" hidden></p>
    <button type="button" class="omni-button omni-button--primary">Summarize</button>
  </div>
</body>
```
