// Settings → General → Otto: how Otto's notifications reach the person. The same
// preferences change when the person tells Otto, since both are stored on the server.
import { CheckIcon, ChevronDownIcon } from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import { SettingsGroup } from "@/components/SettingsGroup";
import { Button } from "@/components/ui/button";
import {
  Command,
  CommandEmpty,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { getNotificationPermission } from "@/lib/browserNotifications";
import { isNativeShell } from "@/lib/nativeBridge";
import { commonTimezones } from "@/lib/timezones";
import {
  OTTO_DESKTOP_ENTRY,
  OTTO_HOUR_LABELS,
  OTTO_QUIET_HOURS_ENTRY,
  OTTO_SOUND_ENTRY,
  OTTO_SUGGESTIONS_ENTRY,
  OTTO_TOASTS_ENTRY,
} from "@/pages/settings/search/catalog/general";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import {
  settingsOverlayProps,
  settingsRuntimeChoiceProps,
} from "@/pages/settings/search/settingsOwnership";
import {
  DEFAULT_OTTO_NOTIFICATION_PREFS,
  type DesktopAlerts,
  type OttoNotificationPrefsPatch,
  type SuggestionFrequency,
  deviceTimeZone,
} from "./ottoNotifications";
import {
  useOttoEnabled,
  useOttoNotificationPrefs,
  useSaveOttoNotificationPrefs,
} from "./ottoQueries";

const DESKTOP_LABELS: Record<DesktopAlerts, string> = {
  needs_you: "Needs you only",
  all: "Needs you and Otto's messages",
  off: "Off",
};

function isDesktopAlerts(value: string): value is DesktopAlerts {
  return value === "needs_you" || value === "all" || value === "off";
}

const SUGGESTION_LABELS: Record<SuggestionFrequency, string> = {
  quiet: "Quiet (1 a day)",
  normal: "Normal (3 a day)",
  more: "Keep me posted (8 a day)",
};

function isSuggestionFrequency(value: string): value is SuggestionFrequency {
  return value === "quiet" || value === "normal" || value === "more";
}

export const OTTO_ALERTS_BLOCKED =
  "Your browser is blocking Otto's alerts. Allow notifications for this site in your browser's settings. In-app notifications still work.";

/** The browser's notification grant, rechecked when the window regains focus. */
function useNotificationPermission(): NotificationPermission | null {
  const [permission, setPermission] = useState(getNotificationPermission);
  useEffect(() => {
    const refresh = () => setPermission(getNotificationPermission());
    window.addEventListener("focus", refresh);
    return () => window.removeEventListener("focus", refresh);
  }, []);
  return permission;
}

/** Shown where desktop alerts are on but the browser blocks them; the desktop app never does. */
export function OttoAlertsBlockedNote({ className }: { className?: string }) {
  const prefs = useOttoNotificationPrefs().data ?? DEFAULT_OTTO_NOTIFICATION_PREFS;
  const permission = useNotificationPermission();
  if (isNativeShell() || prefs.desktop === "off" || permission !== "denied") return null;
  return (
    <p role="status" className={className} data-testid="otto-alerts-blocked">
      {OTTO_ALERTS_BLOCKED}
    </p>
  );
}

/** A zone as people read it, such as "America/New York". */
function zoneLabel(zone: string): string {
  return zone.replaceAll("_", " ");
}

/**
 * The zone Otto reads times in: a searchable list of every zone this browser knows. While
 * none is saved it shows this device's, and picking that one saves it too.
 */
function OttoTimeZonePicker({
  zone,
  saved,
  onChange,
}: {
  zone: string;
  saved: boolean;
  onChange: (zone: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const zones = useMemo(() => commonTimezones(zone), [zone]);
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          variant="outline"
          role="combobox"
          aria-expanded={open}
          {...settingsControlProps(OTTO_QUIET_HOURS_ENTRY, "timezone")}
          className="w-64 justify-between font-normal"
          data-testid="otto-timezone"
          componentId="settings.general.otto_timezone"
        >
          <span className="truncate">{zoneLabel(zone)}</span>
          <ChevronDownIcon className="size-4 shrink-0 opacity-50" aria-hidden />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        {...settingsOverlayProps(OTTO_QUIET_HOURS_ENTRY, "timezone")}
        align="start"
        className="w-72 p-0"
      >
        <Command label="Search time zones">
          <CommandInput
            placeholder="Search time zones…"
            {...settingsControlProps(OTTO_QUIET_HOURS_ENTRY, "timezoneSearch")}
          />
          <CommandList>
            <CommandEmpty>No time zone matches.</CommandEmpty>
            {zones.map((option) => (
              <CommandItem
                key={option}
                value={option}
                keywords={[zoneLabel(option)]}
                aria-checked={option === zone}
                {...settingsRuntimeChoiceProps(OTTO_QUIET_HOURS_ENTRY, "timezone")}
                onSelect={() => {
                  setOpen(false);
                  if (!saved || option !== zone) onChange(option);
                }}
              >
                <span className="min-w-0 flex-1 truncate">{zoneLabel(option)}</span>
                {option === zone && <CheckIcon className="size-4 shrink-0" aria-hidden />}
              </CommandItem>
            ))}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

export function OttoNotificationsGroup() {
  const enabled = useOttoEnabled();
  const prefsQuery = useOttoNotificationPrefs();
  const save = useSaveOttoNotificationPrefs();
  if (!enabled) return null;
  const prefs = prefsQuery.data ?? DEFAULT_OTTO_NOTIFICATION_PREFS;
  const savedZone = prefsQuery.data?.quietHours.timezone;
  // Send only what changed, so a stale tab can't undo another change. Until a zone is saved,
  // a change here also saves this device's; after that, only picking a zone changes it.
  const update = (change: OttoNotificationPrefsPatch) =>
    save.mutate(
      savedZone === null
        ? { ...change, quietHours: { timezone: deviceTimeZone(), ...change.quietHours } }
        : change,
    );
  const updateQuiet = (change: NonNullable<OttoNotificationPrefsPatch["quietHours"]>) =>
    update({ quietHours: change });

  return (
    <SettingsGroup title="Otto" testId="settings-group-otto">
      <div className="flex flex-col gap-4">
        <p className="text-sm text-muted-foreground">
          You can also tell Otto, for example "only tell me about approvals".
        </p>
        <SettingsItem entry={OTTO_TOASTS_ENTRY} className="flex items-start justify-between gap-6">
          <SettingsEntryLabel entry={OTTO_TOASTS_ENTRY} className="flex-1" />
          <Switch
            {...settingsControlProps(OTTO_TOASTS_ENTRY)}
            checked={prefs.toasts}
            onCheckedChange={(toasts) => update({ toasts })}
            className="mt-0.5 shrink-0"
            componentId="settings.general.otto_toasts"
          />
        </SettingsItem>
        <SettingsItem entry={OTTO_SOUND_ENTRY} className="flex items-start justify-between gap-6">
          <SettingsEntryLabel entry={OTTO_SOUND_ENTRY} className="flex-1" />
          <Switch
            {...settingsControlProps(OTTO_SOUND_ENTRY)}
            checked={prefs.sound}
            onCheckedChange={(sound) => update({ sound })}
            className="mt-0.5 shrink-0"
            componentId="settings.general.otto_sound"
          />
        </SettingsItem>
        <SettingsItem
          entry={OTTO_DESKTOP_ENTRY}
          className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3"
        >
          <div className="min-w-0 flex-1">
            <SettingsEntryLabel entry={OTTO_DESKTOP_ENTRY} />
            <OttoAlertsBlockedNote className="mt-1 text-sm text-status-red" />
          </div>
          <Select
            value={prefs.desktop}
            onValueChange={(value) => {
              if (isDesktopAlerts(value)) update({ desktop: value });
            }}
            componentId="settings.general.otto_desktop_alerts"
            valueHasNoPii
          >
            <SelectTrigger {...settingsControlProps(OTTO_DESKTOP_ENTRY)} className="w-64 shrink-0">
              <SelectValue />
            </SelectTrigger>
            <SelectContent {...settingsOverlayProps(OTTO_DESKTOP_ENTRY)}>
              {(Object.keys(DESKTOP_LABELS) as DesktopAlerts[]).map((value) => (
                <SelectItem key={value} value={value}>
                  {DESKTOP_LABELS[value]}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </SettingsItem>
        <SettingsItem
          entry={OTTO_SUGGESTIONS_ENTRY}
          className="flex items-start justify-between gap-6"
        >
          <SettingsEntryLabel entry={OTTO_SUGGESTIONS_ENTRY} className="flex-1" />
          <Select
            value={prefs.suggestions}
            onValueChange={(value) => {
              if (isSuggestionFrequency(value)) update({ suggestions: value });
            }}
            componentId="settings.general.otto_suggestions"
            valueHasNoPii
          >
            <SelectTrigger
              {...settingsControlProps(OTTO_SUGGESTIONS_ENTRY)}
              className="w-64 shrink-0"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent {...settingsOverlayProps(OTTO_SUGGESTIONS_ENTRY)}>
              {(Object.keys(SUGGESTION_LABELS) as SuggestionFrequency[]).map((value) => (
                <SelectItem key={value} value={value}>
                  {SUGGESTION_LABELS[value]}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </SettingsItem>
        <SettingsItem entry={OTTO_QUIET_HOURS_ENTRY} className="flex flex-col gap-3">
          <div className="flex items-start justify-between gap-6">
            <SettingsEntryLabel entry={OTTO_QUIET_HOURS_ENTRY} className="flex-1" />
            <Switch
              {...settingsControlProps(OTTO_QUIET_HOURS_ENTRY)}
              checked={prefs.quietHours.enabled}
              onCheckedChange={(quietEnabled) => updateQuiet({ enabled: quietEnabled })}
              className="mt-0.5 shrink-0"
              componentId="settings.general.otto_quiet_hours"
            />
          </div>
          <div className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
            <span aria-hidden>Working hours</span>
            <Select
              value={String(prefs.quietHours.startHour)}
              disabled={!prefs.quietHours.enabled}
              onValueChange={(value) => updateQuiet({ startHour: Number(value) })}
              componentId="settings.general.otto_quiet_hours_start"
              valueHasNoPii
            >
              <SelectTrigger
                {...settingsControlProps(OTTO_QUIET_HOURS_ENTRY, "start")}
                className="w-28"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent {...settingsOverlayProps(OTTO_QUIET_HOURS_ENTRY, "start")}>
                {OTTO_HOUR_LABELS.map((label, hour) => (
                  <SelectItem
                    key={label}
                    value={String(hour)}
                    disabled={hour === prefs.quietHours.endHour}
                  >
                    {label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <span aria-hidden>to</span>
            <Select
              value={String(prefs.quietHours.endHour)}
              disabled={!prefs.quietHours.enabled}
              onValueChange={(value) => updateQuiet({ endHour: Number(value) })}
              componentId="settings.general.otto_quiet_hours_end"
              valueHasNoPii
            >
              <SelectTrigger
                {...settingsControlProps(OTTO_QUIET_HOURS_ENTRY, "end")}
                className="w-28"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent {...settingsOverlayProps(OTTO_QUIET_HOURS_ENTRY, "end")}>
                {OTTO_HOUR_LABELS.map((label, hour) => (
                  <SelectItem
                    key={label}
                    value={String(hour)}
                    disabled={hour === prefs.quietHours.startHour}
                  >
                    {label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
            <span aria-hidden>Time zone</span>
            <OttoTimeZonePicker
              zone={prefs.quietHours.timezone ?? deviceTimeZone()}
              saved={typeof savedZone === "string"}
              onChange={(timezone) => updateQuiet({ timezone })}
            />
          </div>
          <p className="text-sm text-muted-foreground" data-testid="otto-timezone-note">
            {savedZone === null
              ? "Not saved yet: until you pick a zone, Otto uses UTC for your working hours and daily brief."
              : "Your working hours and Otto's daily brief use this zone."}
          </p>
        </SettingsItem>
        {save.isError && (
          <p role="alert" className="text-sm text-destructive">
            Couldn't save that change. Try again.
          </p>
        )}
      </div>
    </SettingsGroup>
  );
}
