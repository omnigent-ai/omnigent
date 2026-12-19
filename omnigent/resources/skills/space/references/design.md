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

## Illustrated empty state

Whenever there is nothing to show yet, use an illustrated empty state. Explain what the Space is
first, then what will appear; for a Home space, also tell the owner they can ask the Lead to change
it. Adapt the wording to the page. This small Home example uses the kit's theme-aware colours:

```html
<section class="omni-empty" aria-labelledby="empty-title">
  <svg width="96" height="72" viewBox="0 0 96 72" fill="none" aria-hidden="true">
    <rect x="19" y="11" width="58" height="46" rx="5" stroke="currentColor" stroke-width="2" />
    <path d="M29 23h38M29 32h24M29 41h30" stroke="currentColor" stroke-width="2" stroke-linecap="round" />
    <circle cx="70" cy="53" r="10" fill="var(--omni-surface)" stroke="currentColor" stroke-width="2" />
    <path d="M70 48v10M65 53h10" stroke="currentColor" stroke-width="2" stroke-linecap="round" />
  </svg>
  <h2 id="empty-title" class="omni-title" style="color: var(--omni-text)">Your project's Home</h2>
  <p style="max-width: 42rem; margin: 1em auto 0">This is your project's Home. Your Lead builds this page
    for this project and keeps it up to date.
    Results will appear here as the project runs. Ask the Lead in chat to change what it shows.</p>
</section>
```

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
