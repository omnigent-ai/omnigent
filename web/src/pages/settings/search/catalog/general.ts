import { ALT_KEY, MOD_KEY } from "@/components/KeyboardShortcut";
import { PROACTIVE_AGENT_DISPLAY_NAME } from "@/lib/proactiveInbox";

import { settingsEntry, settingsEntryFamily } from "./types";

export const SUBMIT_WITH_MOD_ENTER_ENTRY = settingsEntry({
  id: "submit-with-mod-enter",
  section: "general",
  label: `Submit with ${MOD_KEY} + Enter on desktop`,
  description: `Off: Enter submits and Shift+Enter or ${ALT_KEY}+Enter inserts a newline. On: Enter inserts a newline and ${MOD_KEY}+Enter submits.`,
  keywords: ["composer", "enter", "newline", "send", "submit", "keyboard"],
});

export const ALWAYS_STEER_ENTRY = settingsEntry({
  id: "always-steer",
  section: "general",
  label: "Always steer",
  description:
    "Send follow-ups into the running turn. Harnesses without steering support use them on the next turn.",
  keywords: ["composer", "queue", "follow-up", "send", "interrupt", "running turn"],
});

export const BACKGROUND_SESSION_TITLES_ENTRY = settingsEntry({
  id: "background-session-titles",
  section: "general",
  label: "Automatically name new sessions",
  description: "Name sessions after the first message. Turn off to keep default names.",
  keywords: ["sessions", "titles", "rename", "auto name"],
});

export const SESSION_TITLE_INSTRUCTIONS_ENTRY = settingsEntry({
  id: "session-title-instructions",
  section: "general",
  available: (availability) => availability.sessionTitleInstructions,
  label: "Title instructions",
  description:
    "Guidance for automatic session titles, such as a format, language or prefix. Leave blank to use the server's title instructions, or the default prompt.",
  keywords: [
    "session titles",
    "title format",
    "title prefix",
    "title language",
    "naming",
    "prompt",
  ],
  parts: {
    save: "Save title instructions",
    clear: "Clear title instructions",
    retry: "Retry loading title instructions",
  },
  // Each is revealed in place; while it isn't shown, the reveal lands on the field or Retry.
  presence: {
    save: { states: ["loaded", "saved"] },
    clear: { states: ["saved"] },
    retry: { states: ["load failed"] },
  },
});

export const CODING_AGENT_MODE_ENTRY = settingsEntry({
  id: "coding-agent-mode",
  section: "general",
  label: "Run Claude Code and Codex in a terminal",
  description:
    "On: new sessions open the Claude Code or Codex terminal app. Off: they run through the SDK in the chat view. Existing sessions keep how they started.",
  keywords: ["claude code", "codex", "terminal", "tmux", "sdk", "harness", "native"],
  parts: { retry: "Retry loading the coding agent mode" },
  presence: { retry: { states: ["load failed"] } },
  available: (availability) => availability.codingAgentMode,
});

export const DEFAULT_SYSTEM_PROMPT_ENTRY = settingsEntry({
  id: "default-system-prompt",
  section: "general",
  available: (availability) => availability.defaultSystemPrompt,
  label: "Default system prompt",
  description:
    "Added to the agent's own instructions in all your sessions, from the next time each one starts. Some agents, such as Cursor, don't receive it yet.",
  keywords: ["system prompt", "custom instructions", "personal instructions", "default prompt"],
  parts: {
    save: "Save default system prompt",
    clear: "Clear default system prompt",
    retry: "Retry loading default system prompt",
  },
  // Each is revealed in place; while it isn't shown, the reveal lands on the field or Retry.
  presence: {
    save: { states: ["loaded", "saved"] },
    clear: { states: ["saved"] },
    retry: { states: ["load failed"] },
  },
});

export const OPEN_SUBAGENTS_IN_PANEL_ENTRY = settingsEntry({
  id: "open-subagents-in-panel",
  section: "general",
  label: "Open sub-agents in the Workspace panel",
  description: "Open sub-agent chats beside the main chat. On phones, they still open full screen.",
  keywords: ["sessions", "sub-agents", "subagents", "workspace", "panel", "side by side"],
});

export const HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_ENTRY = settingsEntry({
  id: "hold-notifications-for-background-work",
  section: "general",
  label: "Wait for background work before notifying",
  description:
    "Don't notify about a finished turn, or mark the session unread, while its background tasks, sub-agents or MCP tasks are still running. Approvals and questions still notify.",
  keywords: ["notifications", "unread", "badge", "background tasks", "sub-agents", "mcp", "quiet"],
});

export const TERMINAL_CLIPBOARD_ENTRY = settingsEntry({
  id: "terminal-clipboard",
  section: "general",
  label: "Copying from terminals",
  description:
    "Control copying from all sessions and terminals on this server, in this browser or app. Allowing it lets terminal programs silently replace your clipboard with unwanted text or commands.",
  keywords: ["clipboard", "copy", "osc 52", "paste", "terminal programs"],
  // As the preference select names them.
  choices: ["Ask before copying", "Allow copying", "Block copying"],
});

export const OPEN_LINKS_IN_APP_ENTRY = settingsEntry({
  id: "open-links-in-app",
  // With the Chrome browser, Default browser takes this switch's place.
  available: (availability) => availability.inAppBrowser && !availability.chromeBrowser,
  section: "general",
  label: "Open links in the in-app browser",
  description: `Open chat links in-app, reusing matching tabs. ${MOD_KEY}+click also opens in-app; Shift+click opens your default browser.`,
  keywords: ["links", "browser", "in-app", "tabs", "click"],
});

export const DEFAULT_BROWSER_ENTRY = settingsEntry({
  id: "default-browser",
  available: (availability) => availability.chromeBrowser,
  section: "general",
  label: "Default browser",
  description: `Where chat links and the workspace's new browser tab open. ${MOD_KEY}+click also opens there; Shift+click opens your system browser.`,
  keywords: ["links", "browser", "in-app", "chrome", "tabs", "click", "open links"],
  // As the preference select names them; a plain browser offers no in-app browser.
  choices: ["System browser", "In-app browser", "Chrome browser"],
});

export const CHROME_BROWSER_HOST_CHROME_ENTRY = settingsEntry({
  id: "chrome-browser-host-chrome",
  available: (availability) => availability.chromeBrowser,
  section: "general",
  label: "Run a Chrome browser on this host",
  description:
    "The host runs its own headless Chrome, with its own sign-ins, for its sessions' Chrome browser tab. It starts or stops right away and stays that way when the host restarts. Turning it off reaches every session at once; a session already running when it's turned on gets it the next time it starts. Only the host's owner can change it.",
  keywords: ["chrome", "browser", "host", "machine", "headless", "turn on", "enable", "start"],
  parts: { machine: "Machine", retry: "Try reading this host's Chrome browser again" },
  // The host picker lists the user's online hosts by name.
  overlays: { machine: { runtimeChoices: {} } },
  // Shown only while a read failed in a way that may pass.
  presence: { retry: { states: ["read failed"] } },
});

export const CHROME_BROWSER_PROFILE_SETUP_ENTRY = settingsEntry({
  id: "chrome-browser-profile-setup",
  available: (availability) => availability.chromeBrowser,
  section: "general",
  label: "Advanced: profile setup",
  description:
    "Where the Chrome browser's guided sign-in starts on a host, which pages mean it needs signing in, and which sites' cookies to copy from your Chrome. Saved on the host for sessions started afterwards. Only the host's owner can change it.",
  keywords: [
    "chrome",
    "browser",
    "sign in",
    "sign-in",
    "profile",
    "setup",
    "sso",
    "advanced",
    "copy",
    "cookies",
  ],
  parts: {
    startUrl: "Sign-in start page",
    donePage: "Signed in when this page loads",
    doneRegex: "Signed-in page is a regular expression",
    needsPages: "Needs sign-in",
    needsRegex: "Needs sign-in addresses are regular expressions",
    firstPages: "Needs sign-in until the first sign-in",
    firstRegex: "Needs sign-in until the first sign-in addresses are regular expressions",
    copyDomains: "Sites to copy from your Chrome",
    save: "Save profile setup",
  },
  // A deployment setting with sign-in fields and sites shows read-only, without Save.
  presence: { save: { states: ["editable"] } },
});

export const OPEN_IN_DESKTOP_APP_ENTRY = settingsEntry({
  id: "open-in-desktop-app",
  available: (availability) => availability.desktopAppHandoff,
  section: "general",
  label: "Open conversations in the desktop app",
  description:
    "When a conversation link opens in this browser and the Omnigent desktop app is running, open it there. Your browser may ask once to let this site reach apps on this device.",
  keywords: ["desktop", "app", "links", "browser", "open", "conversation", "hand off"],
});

export const PULL_REQUEST_OPEN_DESTINATION_ENTRY = settingsEntry({
  id: "pull-request-open-destination",
  available: (availability) => availability.pullRequestsV2,
  section: "general",
  label: "Open pull requests in",
  description: `Where a click on a pull request link opens it: in its own tab of the chat's workspace sidebar, or on its code host. ${MOD_KEY}+click or Shift+click opens the link as usual.`,
  keywords: ["links", "pull requests", "sidebar", "workspace", "click", "github", "destination"],
  // The select's base labels; it shows Automatic with what it gives now, e.g. "Automatic (Omnigent)".
  choices: ["Automatic", "Omnigent", "GitHub"],
});

export const PULL_REQUEST_REFRESH_ENTRY = settingsEntry({
  id: "pull-request-refresh",
  available: (availability) => availability.githubReadBudget,
  section: "general",
  label: "Open pull request refresh",
  description:
    "How often an open pull request checks GitHub for changes: every 2 minutes, or every 10 seconds with Faster, which uses more of the host's GitHub API budget. Either way, it pauses while the window isn't focused and slows down while nobody uses it.",
  keywords: ["pull requests", "refresh", "poll", "interval", "github", "api", "rate limit"],
  choices: ["Standard", "Faster"],
});

export const ADMIN_VIEW_ENTRY = settingsEntry({
  id: "admin-view",
  available: (availability) => availability.adminView,
  section: "general",
  label: "Admin view",
  description: "Turn off to use your normal session access.",
  keywords: ["admin", "administrator", "access", "permissions", "view"],
});

export const PROJECT_KANBAN_BOARD_ENTRY = settingsEntry({
  id: "project-kanban-board",
  section: "general",
  available: (availability) => availability.projectKanban,
  label: "Kanban board views",
  description: "Monitor a project's agents in one view and respond the moment one needs you.",
  keywords: ["kanban", "board", "projects", "agents", "view"],
});

export const PROJECT_KANBAN_NESTED_CARDS_ENTRY = settingsEntry({
  id: "project-kanban-nested-cards",
  section: "general",
  available: (availability) => availability.projectKanban,
  label: "Cards for nested sessions",
  description:
    "Give each nested session its own card on project boards, in the lane for its own status. Off shows one card per session family.",
  keywords: ["kanban", "board", "projects", "nested", "family", "cards", "automations"],
});

export const BROWSER_AGENT_TOOLS_ENTRY = settingsEntry({
  id: "browser-agent-tools",
  section: "general",
  available: (availability) => availability.inAppBrowser,
  label: "Advanced browser tools for agents",
  description:
    "Let agents go back and forward, reload, manage tabs, hover, right-click, double-click, drag, scroll, press keys, and use dropdowns and checkboxes in the in-app browser. New sessions use this setting. Turning it off also stops these actions in existing sessions on this device.",
  keywords: ["browser", "agent", "tools", "tabs", "hover", "scroll", "desktop"],
});

export const MANAGED_MEMORY_ENTRY = settingsEntry({
  id: "managed-memory",
  section: "managed-memory",
  available: (availability) => availability.memory === true,
  label: "Managed memory",
  description: "Browse and delete your saved memories.",
  keywords: ["memory", "import", "delete", "opt out", "remember"],
  parts: {
    toggle: "Use managed memory",
    retryPreference: "Retry loading memory setting",
    pathPrefix: "Path prefix",
    filter: "Filter",
    search: "Search memories",
    selectPage: "Select all shown",
    previous: "Previous page",
    next: "Next page",
    delete: "Delete selected memories",
    confirmDelete: "Delete memories",
    retryList: "Retry loading memories",
    retryDetail: "Retry loading memory",
  },
  presence: {
    toggle: { states: ["preference-loaded"] },
    retryPreference: { states: ["preference-error"] },
    pathPrefix: { states: ["path-filter"] },
    filter: { states: ["path-filter"] },
    search: { states: ["search"] },
    previous: { states: ["loaded"] },
    next: { states: ["loaded"] },
    selectPage: { states: ["loaded"] },
    delete: { states: ["loaded"] },
    retryList: { states: ["error"] },
    retryDetail: { states: ["detail-error"] },
    confirmDelete: { overlay: "delete" },
  },
  overlays: { delete: { captured: true, dialogActions: ["Cancel"] } },
  regions: {
    entries: {
      rowActions: {
        view: { dataName: true },
        select: { dataName: true },
        folder: { dataName: true },
        retryFolder: { dataName: true },
        moreInFolder: { dataName: true },
      },
    },
  },
});

export const TRUSTED_REMOTE_HOSTS_ENTRY = settingsEntry({
  id: "trusted-remote-hosts",
  section: "general",
  available: (availability) => availability.inAppBrowser,
  label: "Trusted remote hosts for localhost previews",
  description:
    "Remote hosts whose sessions may open localhost pages in the in-app browser. Trust stays in place until removed; a host id is stable across restarts, so only a brand-new host needs a new entry.",
  keywords: ["trusted", "remote", "host", "localhost", "preview", "sandbox", "desktop"],
  parts: {
    remove: "Remove trusted host",
    add: "Trust host",
    serverUrl: "Server URL",
    hostId: "Host ID",
  },
  nameTemplates: { remove: { before: "Remove trusted host " } },
});

export const PROACTIVE_AGENT_ENTRY = settingsEntry({
  id: "proactive-agent",
  section: "general",
  available: (availability) => availability.proactiveAgent,
  label: PROACTIVE_AGENT_DISPLAY_NAME,
  description:
    "Reads your recent sessions on a schedule and posts follow-ups, related information, and reminders to your Inbox.",
  keywords: ["proactive", "advisor", "inbox", "follow-ups", "reminders", "agent"],
  parts: { toggle: PROACTIVE_AGENT_DISPLAY_NAME, retry: "Retry" },
  presence: { retry: { states: ["could not load"] } },
});

/** The desktop app's shortcut that brings it forward; a row only desktop builds show. */
export const GLOBAL_SHORTCUT_ENTRY = settingsEntry({
  id: "global-shortcut",
  available: (availability) => availability.globalShortcut,
  section: "general",
  label: "Show Omnigent from anywhere",
  description:
    "A system-wide shortcut: it brings Omnigent to the front from any app, even when Omnigent is in the background.",
  keywords: [
    "shortcut",
    "hotkey",
    "keyboard",
    "global",
    "system-wide",
    "any app",
    "desktop",
    "bring to front",
    "window",
  ],
  // Named by the chord it holds, or by the prompt while it records one. The suggestion names
  // the free chord it proposes.
  parts: { recorder: "Shortcut", suggestion: "Use suggested shortcut" },
  nameTemplates: {
    recorder: { before: "Shortcut: " },
    suggestion: { before: "Use ", after: " instead" },
  },
  // Offered only after the shell couldn't register the chord.
  presence: { suggestion: { states: ["shortcut taken by another app"] } },
});

/** The desktop app's shortcut that opens the New Agent panel; macOS, with `floating_composer`. */
export const FLOATING_COMPOSER_SHORTCUT_ENTRY = settingsEntry({
  id: "floating-composer-shortcut",
  available: (availability) => availability.floatingComposerShortcut,
  section: "general",
  label: "Open New Agent from anywhere",
  description:
    "A system-wide shortcut: it opens the New Agent panel from any app, even when Omnigent is in the background.",
  keywords: [
    "shortcut",
    "hotkey",
    "keyboard",
    "global",
    "system-wide",
    "any app",
    "desktop",
    "new agent",
    "panel",
  ],
  // Named by the chord it holds, or by the prompt while it records one. The suggestion names
  // the free chord it proposes.
  parts: { recorder: "New Agent shortcut", suggestion: "Use suggested New Agent shortcut" },
  nameTemplates: {
    recorder: { before: "New Agent shortcut: " },
    suggestion: { before: "Use ", after: " instead" },
  },
  // Offered only after the shell couldn't register the chord.
  presence: { suggestion: { states: ["shortcut taken by another app"] } },
});

/** The desktop app's opt-in to make room for the right sidebar; a row only desktop builds show. */
export const WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_ENTRY = settingsEntry({
  id: "widen-window-for-right-sidebar",
  available: (availability) => availability.widenWindowForRightSidebar,
  section: "general",
  label: "Widen window when opening the right sidebar",
  description:
    "Opening the right sidebar makes the window wider, so the chat keeps its width. Closing it shrinks the window back. Maximized and full-screen windows keep their size.",
  keywords: ["window", "resize", "wider", "width", "sidebar", "workspace", "panel", "desktop"],
});

/** Both system-wide shortcuts' rows, by the shell's shortcut id; one control renders either. */
export const GLOBAL_SHORTCUT_ENTRIES = settingsEntryFamily({
  key: "global-shortcuts",
  members: ["show", "floatingComposer"],
  build: (shortcut) =>
    shortcut === "show" ? GLOBAL_SHORTCUT_ENTRY : FLOATING_COMPOSER_SHORTCUT_ENTRY,
});

export const GENERAL_SETTINGS = [
  SUBMIT_WITH_MOD_ENTER_ENTRY,
  ALWAYS_STEER_ENTRY,
  BACKGROUND_SESSION_TITLES_ENTRY,
  SESSION_TITLE_INSTRUCTIONS_ENTRY,
  CODING_AGENT_MODE_ENTRY,
  DEFAULT_SYSTEM_PROMPT_ENTRY,
  OPEN_SUBAGENTS_IN_PANEL_ENTRY,
  HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_ENTRY,
  TERMINAL_CLIPBOARD_ENTRY,
  OPEN_LINKS_IN_APP_ENTRY,
  DEFAULT_BROWSER_ENTRY,
  CHROME_BROWSER_HOST_CHROME_ENTRY,
  CHROME_BROWSER_PROFILE_SETUP_ENTRY,
  OPEN_IN_DESKTOP_APP_ENTRY,
  PULL_REQUEST_OPEN_DESTINATION_ENTRY,
  PULL_REQUEST_REFRESH_ENTRY,
  ADMIN_VIEW_ENTRY,
  PROJECT_KANBAN_BOARD_ENTRY,
  PROJECT_KANBAN_NESTED_CARDS_ENTRY,
  BROWSER_AGENT_TOOLS_ENTRY,
  TRUSTED_REMOTE_HOSTS_ENTRY,
  PROACTIVE_AGENT_ENTRY,

  GLOBAL_SHORTCUT_ENTRY,
  FLOATING_COMPOSER_SHORTCUT_ENTRY,
  WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_ENTRY,
] as const;
