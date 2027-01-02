/**
 * Controls the source guard accepts as unowned, by site: how many there are and why, shared by
 * the guard and the real-page audit. The whole-tree run must find exactly these; a section's run
 * may find no more than the baseline allows.
 */
export const UNOWNED_CONTROLS: Readonly<Record<string, { count: number; reason: string }>> = {
  "src/components/memory/MemoryManager.tsx › MemoryManager › Button": {
    count: 13,
    reason:
      "Settings controls take ownership through attributes; editing controls are unavailable in Settings.",
  },
  "src/components/memory/MemoryManager.tsx › MemoryManager › Checkbox": {
    count: 1,
    reason: "Memory row action's ownership comes through attributes, which the guard can't read.",
  },
  "src/components/memory/MemoryManager.tsx › MemoryManager › DialogContent": {
    count: 2,
    reason:
      "Delete overlay's owner comes through attributes; the editing overlay is unavailable in Settings.",
  },
  "src/components/memory/MemoryManager.tsx › MemoryManager › Input": {
    count: 1,
    reason: "Memory editing is unavailable in Settings, which supplies no save operation.",
  },
  "src/components/memory/MemoryManager.tsx › MemoryManager › Textarea": {
    count: 1,
    reason: "Memory editing is unavailable in Settings, which supplies no save operation.",
  },
  "src/components/memory/MemoryManager.tsx › MemoryManager › button": {
    count: 1,
    reason: "Memory row action's ownership comes through attributes, which the guard can't read.",
  },
  "src/components/memory/MemoryManager.tsx › MemoryManager › input": {
    count: 2,
    reason: "Memory control's ownership comes through attributes, which the guard can't read.",
  },
  "src/components/memory/MemoryManager.tsx › MemoryTreeFolder › Button": {
    count: 2,
    reason:
      "Memory folder row actions' ownership comes through attributes, which the guard can't read.",
  },
  "src/components/memory/MemoryManager.tsx › MemoryTreeFolder › button": {
    count: 1,
    reason:
      "Memory folder row action's ownership comes through attributes, which the guard can't read.",
  },
  "src/components/FontFamilyCombobox.tsx › FontFamilyCombobox › CommandInput": {
    count: 1,
    reason: "Font family combobox and its popover internals, not yet catalog-owned.",
  },
  "src/components/FontFamilyCombobox.tsx › FontFamilyCombobox › CommandItem": {
    count: 4,
    reason: "Font family combobox and its popover internals, not yet catalog-owned.",
  },
  "src/components/FontFamilyCombobox.tsx › FontFamilyCombobox › PopoverContent": {
    count: 1,
    reason: "Font family combobox and its popover internals, not yet catalog-owned.",
  },
  "src/components/FontFamilyCombobox.tsx › FontFamilyCombobox › button": {
    count: 1,
    reason: "Font family combobox and its popover internals, not yet catalog-owned.",
  },
  "src/components/ModelValueCombobox.tsx › ModelValueCombobox › button": {
    count: 1,
    reason: 'Model field\'s combobox; its accessible name includes "*".',
  },
  "src/components/ModelValueCombobox.tsx › ModelValueCombobox › input": {
    count: 1,
    reason: 'Model field\'s combobox; its accessible name includes "*".',
  },
  "src/components/theme/ThemeColorPicker.tsx › ThemeColorPicker › button": {
    count: 1,
    reason: "Theme color picker popover internals, not named by a row.",
  },
  "src/components/theme/ThemeColorPicker.tsx › ThemeColorPicker › div": {
    count: 1,
    reason: "Theme color picker popover internals, not named by a row.",
  },
  "src/components/theme/ThemeColorPicker.tsx › ThemeColorPicker › input": {
    count: 2,
    reason: "Theme color picker popover internals, not named by a row.",
  },
  "src/pages/settings/HarnessCatalog.tsx › CatalogRow › button": {
    count: 1,
    reason:
      "Skill or plugin row's open button; its region's owner is a prop, which the guard can't read.",
  },
  "src/pages/settings/HarnessCatalog.tsx › PluginPage › SettingsDataRegion": {
    count: 1,
    reason: "Data region's entry is picked at runtime, which the guard can't read.",
  },
  "src/pages/settings/HarnessCatalog.tsx › SKILL_MARKDOWN_COMPONENTS › a": {
    count: 1,
    reason: "Link inside a skill's rendered markdown.",
  },
  "src/pages/settings/HarnessCatalog.tsx › SkillPage › SettingsContent": {
    count: 1,
    reason: "Skill content area's entry is picked at runtime, which the guard can't read.",
  },
  "src/pages/settings/SettingsHarnessesSection.tsx › CredentialCard › button": {
    count: 1,
    reason:
      "Credential card's button; its control is passed in as a prop, which the guard can't read.",
  },
  "src/shell/CliCommandBlock.tsx › CliCommandBlock › Button": {
    count: 1,
    reason:
      "Copy button of the CLI command block the session import panel shows; not in the upstream Settings catalog.",
  },
  "src/shell/CliCommandBlock.tsx › InlineCliCode › button": {
    count: 1,
    reason:
      "Copy button of an inline CLI command in the session import panel's error text; not in the upstream Settings catalog.",
  },
  "src/shell/ImportSessionsPanel.tsx › ImportErrorDetails › summary": {
    count: 1,
    reason:
      "Session import panel's error details disclosure; not in the upstream Settings catalog.",
  },
  "src/shell/ImportSessionsPanel.tsx › ImportSessionsPanel › Link": {
    count: 1,
    reason:
      "Session import panel's link to each newly imported session; not in the upstream Settings catalog.",
  },
  "src/shell/ImportSessionsPanel.tsx › ImportSkippedNotice › summary": {
    count: 1,
    reason:
      "Session import panel's skipped-sessions disclosure; not in the upstream Settings catalog.",
  },
};
