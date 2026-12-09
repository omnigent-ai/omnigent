/**
 * Settings → General → Chrome browser: a host's own profile setup setting, which tells the
 * Chrome browser tab where a guided sign-in starts and which pages need a signed-in profile.
 */

import { useEffect, useId, useMemo, useState } from "react";
import { SettingsGroup } from "@/components/SettingsGroup";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { useHosts } from "@/hooks/useHosts";
import { CHROME_BROWSER_PROFILE_SETUP_ENTRY } from "@/pages/settings/search/catalog/general";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import {
  settingsOverlayProps,
  settingsRuntimeChoiceProps,
} from "@/pages/settings/search/settingsOwnership";
import {
  type ChromeBrowserProfileSetupValue,
  getHostProfileSetup,
  type HostProfileSetupResult,
  saveHostProfileSetup,
} from "./chromeBrowserProfileSetupApi";

/** The fields as the form edits them; plain addresses are prefixes unless a regex box is ticked. */
interface ProfileSetupForm {
  startUrl: string;
  donePage: string;
  doneRegex: boolean;
  needsPages: string;
  needsRegex: boolean;
}

const EMPTY_FORM: ProfileSetupForm = {
  startUrl: "",
  donePage: "",
  doneRegex: false,
  needsPages: "",
  needsRegex: false,
};

/** A saved setting as the form shows it; a field without its `*_match` is a regex, as before. */
export function formFromSetting(setting: ChromeBrowserProfileSetupValue | null): ProfileSetupForm {
  if (setting === null) return EMPTY_FORM;
  return {
    startUrl: setting.setup_start_url ?? "",
    donePage: setting.setup_done_pattern ?? "",
    doneRegex: setting.setup_done_match !== "prefix",
    needsPages: (setting.needs_setup_patterns ?? []).join("\n"),
    needsRegex: setting.needs_setup_match !== "prefix",
  };
}

/**
 * The setting to save from *form*, keeping the fields this page doesn't edit; null when every
 * field is empty, which removes it.
 */
export function settingFromForm(
  form: ProfileSetupForm,
  saved: ChromeBrowserProfileSetupValue | null,
): ChromeBrowserProfileSetupValue | null {
  const needs = form.needsPages
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
  const startUrl = form.startUrl.trim();
  const donePage = form.donePage.trim();
  if (!startUrl && !donePage && needs.length === 0) return null;
  return {
    ...saved,
    setup_start_url: startUrl,
    setup_done_pattern: donePage || null,
    setup_done_match: form.doneRegex ? "regex" : "prefix",
    needs_setup_patterns: needs,
    needs_setup_match: form.needsRegex ? "regex" : "prefix",
  };
}

export function ChromeBrowserSettingsGroup() {
  const { data: hosts, isPending: hostsLoading } = useHosts({ refetchOnFocus: true });
  const onlineHosts = useMemo(
    () => (hosts ?? []).filter((host) => host.status === "online"),
    [hosts],
  );
  const [pickedHostId, setPickedHostId] = useState<string | null>(null);
  const host = onlineHosts.find((h) => h.host_id === pickedHostId) ?? onlineHosts[0] ?? null;
  const hostId = host?.host_id ?? null;

  return (
    <SettingsGroup title="Chrome browser" testId="settings-group-chrome-browser">
      <SettingsItem entry={CHROME_BROWSER_PROFILE_SETUP_ENTRY}>
        <SettingsEntryLabel entry={CHROME_BROWSER_PROFILE_SETUP_ENTRY} />
        {onlineHosts.length === 0 ? (
          <p className="mt-3 text-muted-foreground text-sm">
            {hostsLoading ? "Loading hosts…" : "Connect a host to change its profile setup."}
          </p>
        ) : (
          <div className="mt-4 flex flex-col gap-4">
            <div className="flex items-center gap-2">
              <span className="text-muted-foreground text-ui">Machine</span>
              <Select value={hostId ?? undefined} onValueChange={setPickedHostId}>
                <SelectTrigger
                  {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "machine")}
                  size="sm"
                  className="h-8 w-56"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent
                  {...settingsOverlayProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "machine")}
                >
                  {onlineHosts.map((h) => (
                    <SelectItem
                      key={h.host_id}
                      value={h.host_id}
                      {...settingsRuntimeChoiceProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "machine")}
                    >
                      {h.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            {hostId !== null && <HostProfileSetupForm key={hostId} hostId={hostId} />}
          </div>
        )}
      </SettingsItem>
    </SettingsGroup>
  );
}

function HostProfileSetupForm({ hostId }: { hostId: string }) {
  const startId = useId();
  const doneId = useId();
  const needsId = useId();
  const doneRegexId = useId();
  const needsRegexId = useId();
  const [loaded, setLoaded] = useState<HostProfileSetupResult | null>(null);
  const [form, setForm] = useState<ProfileSetupForm>(EMPTY_FORM);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    let current = true;
    void getHostProfileSetup(hostId).then((result) => {
      if (!current) return;
      setLoaded(result);
      setForm(formFromSetting(result.deployment ?? result.saved));
    });
    return () => {
      current = false;
    };
  }, [hostId]);

  if (loaded === null) return <p className="text-muted-foreground text-sm">Loading…</p>;
  if (loaded.status !== "ok") {
    return (
      <p role="alert" className="text-destructive text-sm">
        {loaded.status === "not_supported"
          ? "This host's Omnigent is too old to save a profile setup. Update Omnigent on the host."
          : (loaded.error ?? "Couldn't read this host's profile setup.")}
      </p>
    );
  }
  const readOnly = loaded.deployment !== null;
  const edit = (change: Partial<ProfileSetupForm>) => {
    setForm((previous) => ({ ...previous, ...change }));
    setNotice(null);
  };

  const save = async () => {
    const setting = settingFromForm(form, loaded.saved);
    if (setting !== null && !setting.setup_start_url) {
      setError("Add a sign-in start page, or clear every field to remove the setup.");
      return;
    }
    setBusy(true);
    setError(null);
    const result = await saveHostProfileSetup(hostId, setting);
    setBusy(false);
    if (result.status !== "ok") {
      setError(result.error ?? "Couldn't save this host's profile setup.");
      return;
    }
    setLoaded(result);
    setForm(formFromSetting(result.saved));
    setNotice(
      result.saved === null
        ? "Removed. Sessions started from now on don't use a profile setup from this host."
        : "Saved. Sessions started from now on use it.",
    );
  };

  return (
    <div className="flex flex-col gap-4">
      {readOnly && (
        <p role="status" className="rounded-md bg-muted px-3 py-2 text-sm">
          Set by your deployment. It applies to every host, so it can&apos;t change here.
        </p>
      )}
      <div className="flex flex-col gap-1.5">
        <label htmlFor={startId} className="font-medium text-sm">
          Sign-in start page
        </label>
        <Input
          id={startId}
          {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "startUrl")}
          value={form.startUrl}
          readOnly={readOnly}
          placeholder="https://sso.example.com/start"
          spellCheck={false}
          onChange={(event) => edit({ startUrl: event.currentTarget.value })}
        />
      </div>
      <div className="flex flex-col gap-1.5">
        <label htmlFor={doneId} className="font-medium text-sm">
          Signed in when this page loads
        </label>
        <Input
          id={doneId}
          {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "donePage")}
          value={form.donePage}
          readOnly={readOnly}
          placeholder="https://app.example.com/home"
          spellCheck={false}
          onChange={(event) => edit({ donePage: event.currentTarget.value })}
        />
        <div className="flex items-center gap-2">
          <Checkbox
            id={doneRegexId}
            {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "doneRegex")}
            checked={form.doneRegex}
            disabled={readOnly}
            onCheckedChange={(value) => edit({ doneRegex: value === true })}
          />
          <label htmlFor={doneRegexId} className="text-muted-foreground text-xs">
            Regular expression (matches the whole address)
          </label>
        </div>
        <p className="text-muted-foreground text-xs">
          Optional. Without it, setup finishes when the sign-in window closes signed in.
        </p>
      </div>
      <div className="flex flex-col gap-1.5">
        <label htmlFor={needsId} className="font-medium text-sm">
          Needs sign-in
        </label>
        <Textarea
          id={needsId}
          {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "needsPages")}
          value={form.needsPages}
          readOnly={readOnly}
          rows={3}
          placeholder={"https://sso.example.com/signin\nhttps://sso.example.com/remediate"}
          spellCheck={false}
          onChange={(event) => edit({ needsPages: event.currentTarget.value })}
        />
        <div className="flex items-center gap-2">
          <Checkbox
            id={needsRegexId}
            {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "needsRegex")}
            checked={form.needsRegex}
            disabled={readOnly}
            onCheckedChange={(value) => edit({ needsRegex: value === true })}
          />
          <label htmlFor={needsRegexId} className="text-muted-foreground text-xs">
            Regular expressions (each matches the whole address)
          </label>
        </div>
        <p className="text-muted-foreground text-xs">
          {form.needsRegex
            ? "One pattern per line. The tab offers sign-in on any page whose whole address matches one."
            : "One address per line. The tab offers sign-in on any page that starts with one."}
        </p>
      </div>
      {!readOnly && (
        <div className="flex items-center gap-3">
          <Button
            size="sm"
            {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "save")}
            disabled={busy}
            onClick={() => void save()}
          >
            Save
          </Button>
          {notice !== null && (
            <span role="status" className="text-muted-foreground text-sm">
              {notice}
            </span>
          )}
        </div>
      )}
      {error !== null && (
        <p role="alert" className="text-destructive text-sm">
          {error}
        </p>
      )}
    </div>
  );
}
