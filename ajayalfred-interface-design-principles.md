---
name: ajayalfred-interface-design-principles
description: Design and refine application interfaces with clear visual hierarchy, consistent geometry, restrained styling, and accessible interactions. Use when arranging content, aligning components, or improving consistency across related screens.
---

# Ajay Alfred – Interface Design Principles

Create calm, precise interfaces that make important content easy to recognize
and supporting information easy to find. Apply these principles within the
existing product language. User requirements, accessibility needs, and the
design system determine the final implementation.

## Establish the visual system

- Inspect related screens and existing components before introducing a pattern.
  Reuse established controls, typography, surfaces, icons, and layout primitives.
- Define a coherent set of spacing, radius, width, and type tokens. Choose values
  appropriate to the product and apply them consistently.
- Match content density to the task. Provide enough space to distinguish groups
  without making the interface needlessly sparse.
- Preserve the meaning and behavior of existing controls, data, permissions,
  and workflows while changing their presentation.

## Reuse patterns across views

- Treat consistency across views as a core design requirement. Reuse established
  patterns so users can carry what they learn from one screen to another.
- Place page and section titles, primary actions, and supporting controls in
  predictable locations across comparable views. Preserve their alignment,
  hierarchy, and ordering as the content changes.
- Reuse shared components and layout patterns to keep those conventions
  consistent over time. Introduce a different pattern only when the task or
  content warrants it; preserve familiar anchors wherever possible.
- Evaluate a view alongside related screens. A cohesive experience should
  reduce the effort required to reorient, find actions, and relearn controls.

## Create a clear hierarchy

- Give each information group a clear focal point. Reduce the size, weight,
  contrast, and decoration of supporting content so it does not compete.
- Use consistent typography for equivalent information roles across screens.
  Reserve larger type for information that merits emphasis.
- Keep related labels and values close together. Use larger gaps to communicate
  boundaries between groups.
- Place equivalent information in predictable positions across sibling
  components. Optional content should not displace their primary information.
- Prefer concise visible text. Move optional explanations into discoverable
  secondary help while keeping essential instructions, warnings, and errors
  visible.

## Use whitespace to create deliberate focus

Whitespace is an active part of the composition. Space around an element
directs attention to it and makes its presence feel intentional. Give important
content room to stand on its own so the visible controls and data points feel
deliberately chosen rather than crowded into the available area.

- Protect empty space around focal content. Do not fill it merely because there
  is room for another element.
- Use space to establish priority, separate unrelated information, and give
  the eye a clear path through the interface.
- Make restraint purposeful: fewer competing elements and generous breathing
  room can communicate importance more clearly than added color or decoration.
- Balance focus with usability. Preserve useful context and keep related
  information close enough to read as a group.

## Align geometry deliberately

- Align related headers, navigation items, content edges, and actions to shared
  visual axes.
- Keep padding balanced. When an inset differs, make the difference serve a
  clear structural purpose.
- Account for line height, icon dimensions, control height, and intrinsic
  spacing when resolving visual gaps. Removing margins alone may not align
  the visible content.
- Center mixed elements as a coherent group rather than aligning their outer
  boxes independently.
- Keep header height stable across comparable states without adding excessive
  empty space.
- Where components form a comparable grid, use shared tracks and stretching to
  create consistent shapes. Avoid isolated fixed dimensions that fight the
  available space or cause content to clip.

## Structure layouts around available space

- Choose column counts from the space available to the component, including
  surrounding navigation and panels.
- Adapt layouts before labels become cramped or controls collide. Allow long
  content, larger text, and translated labels to fit without losing meaning.
- Place persistent navigation, toolbars, and content at the structural levels
  their behavior requires.
- Make scroll ownership deliberate. When controls remain fixed, place the
  scroll region beneath them rather than letting content overlap them.
- Reserve space for scrollbars and keep content and header edges aligned.
- Preserve navigation state, meaningful links, and expected history behavior.

## Use surfaces with restraint

- Apply consistent surface colors, borders, radii, and padding to components
  that serve equivalent roles.
- Use theme tokens and maintain readable contrast across supported themes.
- Keep borders and shadows subtle unless stronger separation serves a clear
  purpose.
- Add nested surfaces only when they clarify a meaningful content group.
- Use dividers to separate meaningful groups rather than decorating every
  heading.

## Preserve control semantics

- Distinguish primary actions from ordinary actions through the established
  button hierarchy. Avoid making every action visually dominant.
- Preserve the visual identity of selection controls when changing action
  styling. Equivalent interactions should remain recognizable.
- Keep titles, contextual help, and actions consistently placed. Align their
  visible centers and avoid layout shifts when optional actions appear.
- Use icons to reinforce meaning. Icon-only controls need accessible names and
  discoverable explanations when their purpose is not self-evident.
- Reuse the design system's status tags and badges. Keep their emphasis
  proportional to the information they communicate.
- Use semantic color consistently and pair it with text or another non-color
  signal. Avoid treating color alone as an explanation.
- Keep motion purposeful and restrained, and respect reduced-motion settings.

## Make data understandable and usable

- Select visualizations according to the question, data type, and comparison
  being communicated.
- Establish a primary result and a quieter supporting context. Avoid a dense
  collection of equally emphasized numbers.
- Explain what values represent, how they are aggregated, and what is excluded.
  Verify those explanations against the implementation or authoritative source.
- Distinguish missing values, zero values, snapshots, totals, and incomplete
  periods. Never invent data to complete a visual composition.
- Present readable dates, units, and time context beside the controls they
  describe. Remove redundant reporting text elsewhere.
- Make chart inspection available through the input methods the interface
  supports, including keyboard access. Keep selected points, guides, and
  tooltips visually aligned.
- Keep tooltip content legible and within view. Supplement summary information
  with access to underlying records when that workflow exists.

## Refine without losing coherence

- Interpret a request at its intended scope. Inspect the actual component
  before assuming which pattern or interaction the user means.
- Treat the latest correction as the current direction. Do not turn discarded
  experiments into permanent rules.
- When a new direction needs discussion, make the layout concrete before
  implementation. Use the simplest representation sufficient for review.
- Resolve related inconsistencies through shared components when appropriate,
  while keeping changes within the requested scope.
- Follow the environment's verification requirements and choose checks
  proportionate to the change. Do not claim visual validation that was not
  performed or treat this guide as authorization for external actions.
- Report what changed and give the user a concrete way to inspect the result.
