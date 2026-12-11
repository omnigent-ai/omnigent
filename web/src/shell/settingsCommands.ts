// ⌘K rows for settings people change often: the appearance mode, the terminal theme, two
// chat switches, pane corners, where pull requests open and the file viewer's sticky scroll, each one row with a page of its values.
// Each shares its name, choices and write path with its Settings control or saved preference.

import { useMemo } from "react";
import { useTheme } from "next-themes";
import {
  ExternalLinkIcon,
  FoldVerticalIcon,
  type LucideIcon,
  MonitorIcon,
  PanelRightIcon,
  PanelsTopLeftIcon,
  PinIcon,
  SendIcon,
  SquareIcon,
} from "lucide-react";

import { normalizeThemeMode, type ThemeMode } from "@/components/theme/themeMode";
import {
  TERMINAL_THEME_OPTIONS,
  THEME_MODE_OPTIONS,
  themeModeLabel,
} from "@/components/theme/themeModeOptions";
import { useTerminalThemeMode } from "@/components/theme/useTerminalIsDark";
import { useAlwaysSteer, writeAlwaysSteer } from "@/lib/alwaysSteerPreferences";
import {
  isPaneCornersChoice,
  PANE_CORNERS_CHOICES,
  PANE_CORNERS_LABELS,
  type PaneCornersChoice,
  paneCornersPreference,
} from "@/lib/paneCornersPreference";
import { useHostTheme } from "@/lib/embedded";
import { useStickyScroll, writeStickyScroll } from "@/lib/fileViewPreferences";
import {
  isPullRequestOpenIntent,
  PULL_REQUEST_OPEN_DESTINATION_LABELS,
  PULL_REQUEST_OPEN_INTENTS,
  type PullRequestOpenDestinationState,
  type PullRequestOpenIntent,
  pullRequestOpenIntentPreference,
  usePullRequestOpenDestinationState,
} from "@/lib/pullRequestOpenDestination";
import {
  useFoldAssistantNarration,
  writeFoldAssistantNarration,
} from "@/lib/foldNarrationPreferences";
import {
  isTerminalThemeMode,
  type TerminalThemeMode,
  writeTerminalThemeMode,
} from "@/lib/terminalThemePreferences";
import {
  ALWAYS_STEER_ENTRY,
  PULL_REQUEST_OPEN_DESTINATION_ENTRY,
} from "@/pages/settings/search/catalog/general";
import {
  PANE_CORNERS_ENTRY,
  SHOW_FINAL_ANSWER_ENTRY,
  TERMINAL_THEME_ENTRY,
} from "@/pages/settings/search/catalog/appearance";
import { HIDDEN, type PaletteCommand } from "@/store/paletteCommands";
import { booleanSetting, type PaletteSetting, settingCommand } from "@/store/paletteSettings";

import { type PaneCornersState, usePaneCorners } from "./useFloatingPanes";
import { useTabsSidebar } from "./useTabsSidebar";

/** An on/off setting, named as Settings shows it. */
interface SettingSwitch {
  id: string;
  label: string;
  icon: LucideIcon;
  keywords: readonly string[];
}

export const SHOW_FINAL_ANSWER_SETTING: SettingSwitch = {
  id: SHOW_FINAL_ANSWER_ENTRY.id,
  label: SHOW_FINAL_ANSWER_ENTRY.label,
  icon: FoldVerticalIcon,
  keywords: SHOW_FINAL_ANSWER_ENTRY.keywords,
};

export const ALWAYS_STEER_SETTING: SettingSwitch = {
  id: ALWAYS_STEER_ENTRY.id,
  label: ALWAYS_STEER_ENTRY.label,
  icon: SendIcon,
  keywords: ALWAYS_STEER_ENTRY.keywords,
};

/** Whether the file viewer pins the lines that open the scopes around the top of the view. */
export function stickyScrollSetting(
  enabled: boolean,
  offered: boolean,
  write: (enabled: boolean) => void = writeStickyScroll,
): PaletteSetting {
  return booleanSetting({
    id: "file-viewer.sticky-scroll",
    owner: "app",
    label: "Sticky scroll",
    icon: PinIcon,
    keywords: ["sticky", "scroll", "scopes", "breadcrumbs", "pinned", "header", "file", "code"],
    // Only the tabs sidebar's code viewer pins scopes.
    availability: offered ? undefined : HIDDEN,
    enabled,
    write,
  });
}

/** The appearance mode; embedded in Databricks, System reads "Use Databricks setting". */
export function appearanceModeSetting(
  current: ThemeMode,
  followsHost: boolean,
  setMode: (mode: ThemeMode) => void,
): PaletteSetting {
  return {
    id: "appearance-mode",
    owner: "app",
    label: "Appearance",
    icon: THEME_MODE_OPTIONS.find((option) => option.mode === current)?.icon ?? MonitorIcon,
    keywords: ["theme", "mode", "dark mode", "light mode"],
    current,
    choices: THEME_MODE_OPTIONS.map((option) => ({
      value: option.mode,
      label: themeModeLabel(option.mode, followsHost),
    })),
    choose: (mode) => setMode(normalizeThemeMode(mode)),
  };
}

/** The terminal theme: Match app, Light or Dark. */
export function terminalThemeSetting(
  current: TerminalThemeMode,
  write: (mode: TerminalThemeMode) => void = writeTerminalThemeMode,
): PaletteSetting {
  return {
    id: TERMINAL_THEME_ENTRY.id,
    owner: "app",
    label: TERMINAL_THEME_ENTRY.label,
    icon: TERMINAL_THEME_OPTIONS.find((option) => option.mode === current)?.icon ?? MonitorIcon,
    keywords: TERMINAL_THEME_ENTRY.keywords,
    current,
    choices: TERMINAL_THEME_OPTIONS.map((option) => ({
      value: option.mode,
      label: option.label,
    })),
    choose: (mode) => {
      if (isTerminalThemeMode(mode)) write(mode);
    },
  };
}

/** An on/off switch, named as Settings shows it. */
export function settingSwitchSetting(
  setting: SettingSwitch,
  enabled: boolean,
  write: (enabled: boolean) => void,
): PaletteSetting {
  return booleanSetting({ ...setting, owner: "app", enabled, write });
}

const PANE_CORNERS_DESCRIPTIONS: Record<PaneCornersChoice, string> = {
  automatic: "Follows this server's default for floating panes.",
  floating: "Show the chat and workspace sidebar as rounded cards.",
  sharp: "Show the chat and workspace sidebar edge to edge.",
};

/**
 * Floating panes or sharp corners on this device. Automatic follows the server's policy and
 * names what it gives now; the row shows only where the floating design exists.
 */
export function paneCornersSetting(
  { available, choice, policyFloating, floating }: PaneCornersState,
  write: (choice: PaneCornersChoice) => void = (next) => paneCornersPreference.write(next),
): PaletteSetting {
  return {
    id: PANE_CORNERS_ENTRY.id,
    owner: "app",
    label: PANE_CORNERS_ENTRY.label,
    icon: floating ? PanelsTopLeftIcon : SquareIcon,
    keywords: PANE_CORNERS_ENTRY.keywords,
    current: choice,
    availability: available ? undefined : HIDDEN,
    choices: PANE_CORNERS_CHOICES.map((value) => ({
      value,
      label:
        value === "automatic"
          ? `Automatic (${PANE_CORNERS_LABELS[policyFloating ? "floating" : "sharp"]})`
          : PANE_CORNERS_LABELS[value],
      description: PANE_CORNERS_DESCRIPTIONS[value],
    })),
    choose: (value) => {
      if (isPaneCornersChoice(value)) write(value);
    },
  };
}

const PULL_REQUEST_OPEN_DESCRIPTIONS: Record<PullRequestOpenIntent, string> = {
  automatic: "Follows this server's default for pull request links.",
  omnigent: "Show it in its own tab of the chat's workspace sidebar.",
  github: "Open it on its code host, such as GitHub.",
};

/**
 * Where a click on a pull request link opens it, on this device. Automatic follows the server's
 * policy and names what it gives now; the row shows only with Pull Requests v2.
 */
export function pullRequestOpenDestinationSetting(
  { available, intent, automatic }: PullRequestOpenDestinationState,
  write: (intent: PullRequestOpenIntent) => void = (next) =>
    pullRequestOpenIntentPreference.write(next),
): PaletteSetting {
  const chosen = intent === "automatic" ? automatic : intent;
  return {
    id: PULL_REQUEST_OPEN_DESTINATION_ENTRY.id,
    owner: "app",
    label: PULL_REQUEST_OPEN_DESTINATION_ENTRY.label,
    icon: chosen === "omnigent" ? PanelRightIcon : ExternalLinkIcon,
    keywords: PULL_REQUEST_OPEN_DESTINATION_ENTRY.keywords,
    current: intent,
    availability: available ? undefined : HIDDEN,
    choices: PULL_REQUEST_OPEN_INTENTS.map((value) => ({
      value,
      label:
        value === "automatic"
          ? `Automatic (${PULL_REQUEST_OPEN_DESTINATION_LABELS[automatic]})`
          : PULL_REQUEST_OPEN_DESTINATION_LABELS[value],
      description: PULL_REQUEST_OPEN_DESCRIPTIONS[value],
    })),
    choose: (value) => {
      if (isPullRequestOpenIntent(value)) write(value);
    },
  };
}

/** Every setting row above, current as the settings change here or in another window. */
export function useSettingsCommands(): PaletteCommand[] {
  const { theme, setTheme } = useTheme();
  const mode = normalizeThemeMode(theme);
  const followsHost = useHostTheme() !== undefined;
  const terminalTheme = useTerminalThemeMode();
  const showFinalAnswer = useFoldAssistantNarration();
  const alwaysSteer = useAlwaysSteer();
  const paneCorners = usePaneCorners();
  const pullRequestOpen = usePullRequestOpenDestinationState();
  const stickyScroll = useStickyScroll();
  const tabsSidebar = useTabsSidebar();
  return useMemo(
    () => [
      settingCommand(appearanceModeSetting(mode, followsHost, setTheme)),
      settingCommand(terminalThemeSetting(terminalTheme)),
      settingCommand(
        settingSwitchSetting(
          SHOW_FINAL_ANSWER_SETTING,
          showFinalAnswer,
          writeFoldAssistantNarration,
        ),
      ),
      settingCommand(settingSwitchSetting(ALWAYS_STEER_SETTING, alwaysSteer, writeAlwaysSteer)),
      settingCommand(paneCornersSetting(paneCorners)),
      settingCommand(pullRequestOpenDestinationSetting(pullRequestOpen)),
      settingCommand(stickyScrollSetting(stickyScroll, tabsSidebar)),
    ],
    [
      mode,
      followsHost,
      setTheme,
      terminalTheme,
      showFinalAnswer,
      alwaysSteer,
      paneCorners,
      pullRequestOpen,
      stickyScroll,
      tabsSidebar,
    ],
  );
}
