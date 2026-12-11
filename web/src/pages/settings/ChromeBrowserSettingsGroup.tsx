/**
 * Settings → General → Chrome browser: whether a host runs its own Chrome for the Chrome browser
 * tab, and the host's own profile setup setting, which tells the tab where a guided sign-in
 * starts, which pages need a signed-in profile, and which sites "Copy from my Chrome" starts with.
 */

import { type ReactNode, useEffect, useId, useMemo, useRef, useState } from "react";
import { SettingsGroup } from "@/components/SettingsGroup";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { useHosts } from "@/hooks/useHosts";
import { nextReconnectDelay } from "@/lib/reconnectBackoff";
import { useSearchParams } from "@/lib/routing";
import {
  CHROME_BROWSER_HOST_CHROME_ENTRY,
  CHROME_BROWSER_PROFILE_SETUP_ENTRY,
} from "@/pages/settings/search/catalog/general";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import {
  settingsOverlayProps,
  settingsRuntimeChoiceProps,
} from "@/pages/settings/search/settingsOwnership";
import { getHostChrome, type HostChromeResult, saveHostChrome } from "./chromeBrowserHostChromeApi";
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
  firstPages: string;
  firstRegex: boolean;
  copyDomains: string;
}

const EMPTY_FORM: ProfileSetupForm = {
  startUrl: "",
  donePage: "",
  doneRegex: false,
  needsPages: "",
  needsRegex: false,
  firstPages: "",
  firstRegex: false,
  copyDomains: "",
};

/** A setting as the form shows it; a field without its `*_match` defaults to regex. */
export function formFromSetting(setting: ChromeBrowserProfileSetupValue | null): ProfileSetupForm {
  if (setting === null) return EMPTY_FORM;
  return {
    startUrl: setting.setup_start_url ?? "",
    donePage: setting.setup_done_pattern ?? "",
    doneRegex: setting.setup_done_match !== "prefix",
    needsPages: (setting.needs_setup_patterns ?? []).join("\n"),
    needsRegex: setting.needs_setup_match !== "prefix",
    firstPages: (setting.first_setup_patterns ?? []).join("\n"),
    firstRegex: setting.first_setup_match !== "prefix",
    copyDomains: (setting.copy_sign_in_domains ?? []).join("\n"),
  };
}

function lines(text: string): string[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
}

/**
 * The setting to save from *form*, keeping keys this page doesn't edit from *base*; null when
 * every field is empty, which removes it.
 */
export function settingFromForm(
  form: ProfileSetupForm,
  base: ChromeBrowserProfileSetupValue | null,
): ChromeBrowserProfileSetupValue | null {
  const needs = lines(form.needsPages);
  const first = lines(form.firstPages);
  const copyDomains = lines(form.copyDomains);
  const startUrl = form.startUrl.trim();
  const donePage = form.donePage.trim();
  if (!startUrl && !donePage && needs.length === 0 && first.length === 0) {
    if (copyDomains.length === 0) return null;
  }
  const { setup_start_url: _previousStart, ...kept } = base ?? {};
  return {
    ...kept,
    // Without a start page, the setting only lists the sites to copy.
    ...(startUrl ? { setup_start_url: startUrl } : {}),
    setup_done_pattern: donePage || null,
    setup_done_match: form.doneRegex ? "regex" : "prefix",
    needs_setup_patterns: needs,
    needs_setup_match: form.needsRegex ? "regex" : "prefix",
    first_setup_patterns: first,
    first_setup_match: form.firstRegex ? "regex" : "prefix",
    // Left out until set, as hosts that predate it expect.
    ...(copyDomains.length > 0 || kept.copy_sign_in_domains !== undefined
      ? { copy_sign_in_domains: copyDomains }
      : {}),
  };
}

/** Which parts of the setting the server's own setting sets, so they can't change here. */
export interface DeploymentCovers {
  /** The sign-in fields: start page, signed-in page and the needs-sign-in lists. */
  signIn: boolean;
  /** The sites to copy from your Chrome. */
  sites: boolean;
}

function setsSignIn(setting: ChromeBrowserProfileSetupValue | null): boolean {
  return Boolean(setting?.setup_start_url);
}

function setsSites(setting: ChromeBrowserProfileSetupValue | null): boolean {
  return (setting?.copy_sign_in_domains ?? []).length > 0;
}

/**
 * The host takes the sign-in fields from the first setting with a start page, and the sites
 * from the first that lists any, so the server's setting covers each part only when it sets it.
 */
export function deploymentCovers(
  deployment: ChromeBrowserProfileSetupValue | null,
): DeploymentCovers {
  return { signIn: setsSignIn(deployment), sites: setsSites(deployment) };
}

/** The form as the host applies it: each part from the first of server, saved, environment. */
export function shownForm(
  deployment: ChromeBrowserProfileSetupValue | null,
  saved: ChromeBrowserProfileSetupValue | null,
  environment: ChromeBrowserProfileSetupValue | null = null,
): ProfileSetupForm {
  const order = [deployment, saved, environment];
  const signIn = order.find(setsSignIn) ?? saved ?? environment;
  const sites = order.find(setsSites) ?? null;
  return { ...formFromSetting(signIn ?? null), copyDomains: formFromSetting(sites).copyDomains };
}

/** The setting to save: the editable parts from *form*, the covered ones as in *base*. */
export function editableSetting(
  form: ProfileSetupForm,
  base: ChromeBrowserProfileSetupValue | null,
  covers: DeploymentCovers,
): ChromeBrowserProfileSetupValue | null {
  const before = formFromSetting(base);
  const { copyDomains, ...signInPart } = form;
  return settingFromForm(
    {
      ...(covers.signIn ? before : { ...before, ...signInPart }),
      copyDomains: covers.sites ? before.copyDomains : copyDomains,
    },
    base,
  );
}

/** The hint under an address list, for plain prefixes or regexes. */
function listHint(regex: boolean, when: string): string {
  return regex
    ? `One pattern per line. The tab offers sign-in on any page whose whole address matches one${when}.`
    : `One address per line. The tab offers sign-in on any page that starts with one${when}.`;
}

/** A labeled address field with its regular-expression box; the controls come from the caller. */
function PatternField({
  label,
  fieldId,
  regexId,
  regexLabel,
  hint,
  field,
  regexBox,
}: {
  label: string;
  fieldId: string;
  regexId: string;
  regexLabel: string;
  hint: string;
  field: ReactNode;
  regexBox: ReactNode;
}) {
  return (
    <div className="flex flex-col gap-1.5">
      <label htmlFor={fieldId} className="font-medium text-sm">
        {label}
      </label>
      {field}
      <div className="flex items-center gap-2">
        {regexBox}
        <label htmlFor={regexId} className="text-muted-foreground text-xs">
          {regexLabel}
        </label>
      </div>
      <p className="text-muted-foreground text-xs">{hint}</p>
    </div>
  );
}

export function ChromeBrowserSettingsGroup() {
  // The Chrome browser tab's link names its session's host, which may be a sandbox host the
  // picker otherwise hides.
  const [searchParams] = useSearchParams();
  const requestedHostId = searchParams.get("host");
  const { data: hosts, isPending: hostsLoading } = useHosts({
    refetchOnFocus: true,
    sourceHostId: requestedHostId,
  });
  const onlineHosts = useMemo(
    () => (hosts ?? []).filter((host) => host.status === "online"),
    [hosts],
  );
  const [pickedHostId, setPickedHostId] = useState<string | null>(requestedHostId);
  useEffect(() => {
    if (requestedHostId !== null) setPickedHostId(requestedHostId);
  }, [requestedHostId]);
  // The first online host is picked once; after that the pick never changes by itself, so a
  // host dropping offline while its form has edits doesn't swap the form to another machine.
  const hostId = pickedHostId ?? onlineHosts[0]?.host_id ?? null;
  useEffect(() => {
    if (pickedHostId === null && hostId !== null) setPickedHostId(hostId);
  }, [pickedHostId, hostId]);
  const pickedHost = (hosts ?? []).find((h) => h.host_id === hostId) ?? null;
  const offline = hostId !== null && !onlineHosts.some((h) => h.host_id === hostId);

  const noHosts = onlineHosts.length === 0 && hostId === null;
  const machinePicker = (
    <div className="flex items-center gap-2">
      <span className="text-muted-foreground text-ui">Machine</span>
      <Select value={hostId ?? undefined} onValueChange={setPickedHostId}>
        <SelectTrigger
          {...settingsControlProps(CHROME_BROWSER_HOST_CHROME_ENTRY, "machine")}
          size="sm"
          className="h-8 w-56"
        >
          <SelectValue />
        </SelectTrigger>
        <SelectContent {...settingsOverlayProps(CHROME_BROWSER_HOST_CHROME_ENTRY, "machine")}>
          {offline && pickedHost !== null && (
            <SelectItem
              value={pickedHost.host_id}
              disabled
              {...settingsRuntimeChoiceProps(CHROME_BROWSER_HOST_CHROME_ENTRY, "machine")}
            >
              {pickedHost.name} (offline)
            </SelectItem>
          )}
          {onlineHosts.map((h) => (
            <SelectItem
              key={h.host_id}
              value={h.host_id}
              {...settingsRuntimeChoiceProps(CHROME_BROWSER_HOST_CHROME_ENTRY, "machine")}
            >
              {h.name}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );

  return (
    <SettingsGroup title="Chrome browser" testId="settings-group-chrome-browser">
      <SettingsItem entry={CHROME_BROWSER_HOST_CHROME_ENTRY}>
        {hostId === null ? (
          <>
            <SettingsEntryLabel entry={CHROME_BROWSER_HOST_CHROME_ENTRY} />
            <p className="mt-3 text-muted-foreground text-sm">
              {hostsLoading ? "Loading hosts…" : "Connect a host to run a Chrome browser on it."}
            </p>
          </>
        ) : (
          <HostChromeSetting
            key={hostId}
            hostId={hostId}
            offline={offline}
            machinePicker={machinePicker}
          />
        )}
      </SettingsItem>
      <SettingsItem
        entry={CHROME_BROWSER_PROFILE_SETUP_ENTRY}
        className="mt-4 border-t border-border pt-4"
      >
        <SettingsEntryLabel entry={CHROME_BROWSER_PROFILE_SETUP_ENTRY} />
        {noHosts ? (
          <p className="mt-3 text-muted-foreground text-sm">
            {hostsLoading ? "Loading hosts…" : "Connect a host to change its profile setup."}
          </p>
        ) : (
          <div className="mt-4 flex flex-col gap-4">
            {offline && (
              <p role="status" className="rounded-md bg-muted px-3 py-2 text-sm">
                This host went offline. Your changes are kept; save once it&apos;s back, or pick
                another machine.
              </p>
            )}
            {hostId !== null && (
              <HostProfileSetupForm key={hostId} hostId={hostId} offline={offline} />
            )}
          </div>
        )}
      </SettingsItem>
    </SettingsGroup>
  );
}

/** What the switch's answer tells the owner, once the host has turned Chrome on or off. */
function switchedNotice(enabled: boolean): string {
  return enabled
    ? "On. Sessions started from now on get this host's Chrome browser; one already running gets it the next time it starts."
    : "Off. The host stopped its Chrome, and its sessions' Chrome browser tabs now say none is set up.";
}

/**
 * Reads that fail like this fail again however often they are retried: a host or server too
 * old, another user's host, or a 404 such as the feature turned off or an unknown host.
 */
const FINAL_READ_STATUSES = new Set([
  "not_supported",
  "server_not_supported",
  "forbidden",
  "not_found",
]);
/** How often a failed read is retried before waiting for the host to reconnect. */
const READ_RETRIES = 6;

/** Why the switch can't show: an old host or server, or the read's own error. */
function loadErrorText(result: HostChromeResult): string {
  if (result.status === "not_supported") {
    return "This host's Omnigent is too old to turn its Chrome browser on here. Update Omnigent on the host, or start it with omnigent host --chrome-browser.";
  }
  if (result.status === "server_not_supported") {
    return "This server is too old to turn a host's Chrome browser on here. Update the server, or start the host with omnigent host --chrome-browser.";
  }
  return result.error ?? "Couldn't read whether this host runs a Chrome browser.";
}

/** The switch for one host's own Chrome, under the machine picker. */
function HostChromeSetting({
  hostId,
  offline,
  machinePicker,
}: {
  hostId: string;
  offline: boolean;
  machinePicker: ReactNode;
}) {
  // The host's last answer; kept through a refused change, which reports the state it left.
  const [state, setState] = useState<HostChromeResult | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  // Whether a failed read may succeed if tried again; Try again shows while it might.
  const [retryable, setRetryable] = useState(false);
  // Bumped by Try again, to read afresh.
  const [readRequest, setReadRequest] = useState(0);
  // Bumped when a change starts and ends, so no read sent before or during it overwrites it.
  const changes = useRef(0);

  // Read when the host is picked or comes back online, and retry a read that failed with
  // backoff, so a passing failure doesn't leave the switch missing.
  useEffect(() => {
    if (offline) return;
    let current = true;
    let retry: ReturnType<typeof setTimeout> | undefined;
    const read = (failures: number) => {
      const changesBefore = changes.current;
      void getHostChrome(hostId).then((result) => {
        if (!current || changes.current !== changesBefore) return;
        if (result.answered) {
          setState(result);
          setLoadError(null);
          setRetryable(false);
          return;
        }
        const mightSucceed = !FINAL_READ_STATUSES.has(result.status);
        setLoadError(loadErrorText(result));
        setRetryable(mightSucceed);
        if (mightSucceed && failures < READ_RETRIES) {
          retry = setTimeout(() => read(failures + 1), nextReconnectDelay(failures + 1));
        }
      });
    };
    read(0);
    return () => {
      current = false;
      clearTimeout(retry);
    };
  }, [hostId, offline, readRequest]);

  const toggle = async (enabled: boolean) => {
    changes.current += 1;
    setBusy(true);
    setError(null);
    setNotice(null);
    const result = await saveHostChrome(hostId, enabled);
    // Again now: a retry may have started while the change was in flight.
    changes.current += 1;
    setBusy(false);
    if (result.answered) {
      setState(result);
      setLoadError(null);
      setRetryable(false);
    }
    if (result.status === "ok") setNotice(switchedNotice(result.enabled));
    else setError(result.error ?? "Couldn't change this host's Chrome browser.");
  };

  return (
    <>
      <div className="flex items-start justify-between gap-6">
        <SettingsEntryLabel entry={CHROME_BROWSER_HOST_CHROME_ENTRY} />
        {state !== null && (
          <Switch
            {...settingsControlProps(CHROME_BROWSER_HOST_CHROME_ENTRY)}
            checked={state.enabled}
            disabled={busy || offline || state.external}
            onCheckedChange={(enabled) => void toggle(enabled)}
            className="mt-0.5 shrink-0"
            componentId="settings.general.chrome_browser_host_chrome"
          />
        )}
      </div>
      <div className="mt-4 flex flex-col gap-3">
        {machinePicker}
        {state === null && loadError === null && (
          <p className="text-muted-foreground text-sm">
            {offline
              ? "This host is offline. Its Chrome browser setting shows once it's back."
              : "Loading…"}
          </p>
        )}
        {loadError !== null && (
          <p role="alert" className="text-destructive text-sm">
            {loadError}
          </p>
        )}
        {loadError !== null && retryable && (
          <div>
            <Button
              size="sm"
              variant="outline"
              {...settingsControlProps(CHROME_BROWSER_HOST_CHROME_ENTRY, "retry")}
              onClick={() => setReadRequest((count) => count + 1)}
            >
              Try again
            </Button>
          </div>
        )}
        {state?.external && (
          <p role="status" className="rounded-md bg-muted px-3 py-2 text-sm">
            This host uses the Chrome that OMNIGENT_CHROME_BROWSER_CDP_URL names, so it doesn&apos;t
            run its own.
          </p>
        )}
        {state?.requestedByFlag && (
          <p role="status" className="rounded-md bg-muted px-3 py-2 text-sm">
            This host was started with --chrome-browser, which turns its Chrome on each time it
            starts.
          </p>
        )}
        {busy && <p className="text-muted-foreground text-sm">Waiting for the host…</p>}
        {notice !== null && (
          <p role="status" className="text-muted-foreground text-sm">
            {notice}
          </p>
        )}
        {error !== null && (
          <p role="alert" className="text-destructive text-sm">
            {error}
          </p>
        )}
      </div>
    </>
  );
}

function HostProfileSetupForm({ hostId, offline }: { hostId: string; offline: boolean }) {
  const startId = useId();
  const doneId = useId();
  const needsId = useId();
  const firstId = useId();
  const doneRegexId = useId();
  const needsRegexId = useId();
  const firstRegexId = useId();
  const copyDomainsId = useId();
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
      setForm(shownForm(result.deployment, result.saved, result.environment));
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
  const covers = deploymentCovers(loaded.deployment);
  const readOnly = covers.signIn && covers.sites;
  // Fields don't change while a save is in flight, so its answer never overwrites typing.
  const locked = covers.signIn || busy;
  const sitesLocked = covers.sites || busy;
  const fromEnvironment = !readOnly && loaded.saved === null && loaded.environment !== null;
  const edit = (change: Partial<ProfileSetupForm>) => {
    setForm((previous) => ({ ...previous, ...change }));
    setNotice(null);
    setError(null);
  };

  const save = async () => {
    // Unedited keys come from what applies now: the saved value, else the environment's.
    const setting = editableSetting(form, loaded.saved ?? loaded.environment, covers);
    const signInFields =
      !covers.signIn &&
      (form.donePage.trim() !== "" ||
        lines(form.needsPages).length > 0 ||
        lines(form.firstPages).length > 0);
    if (setting !== null && !setting.setup_start_url && signInFields) {
      setError("Add a sign-in start page, or clear the sign-in fields to only copy sites.");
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
    setForm(shownForm(result.deployment, result.saved, result.environment));
    if (result.saved !== null) setNotice("Saved. Sessions started from now on use it.");
    else if (result.environment !== null) {
      setNotice("Removed. Sessions started from now on use this host's environment value.");
    } else {
      setNotice("Removed. Sessions started from now on don't use a profile setup from this host.");
    }
  };

  return (
    <div className="flex flex-col gap-4">
      {(covers.signIn || covers.sites) && (
        <p role="status" className="rounded-md bg-muted px-3 py-2 text-sm">
          {readOnly
            ? "Set by your deployment. It applies to every host, so it can't change here."
            : covers.signIn
              ? "The sign-in fields are set by your deployment, for every host. The sites to copy are this host's own."
              : "The sites to copy are set by your deployment, for every host. The sign-in fields are this host's own."}
        </p>
      )}
      {fromEnvironment && (
        <p role="status" className="rounded-md bg-muted px-3 py-2 text-sm">
          From this host&apos;s environment (OMNIGENT_CHROME_BROWSER_PROFILE_SETUP). Saving stores
          it on the host, where it replaces that value.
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
          readOnly={locked}
          placeholder="https://sso.example.com/start"
          spellCheck={false}
          onChange={(event) => edit({ startUrl: event.currentTarget.value })}
        />
      </div>
      <PatternField
        label="Signed in when this page loads"
        fieldId={doneId}
        regexId={doneRegexId}
        regexLabel="Regular expression (matches the whole address)"
        hint="Optional. Without it, setup finishes when the sign-in window closes signed in."
        field={
          <Input
            id={doneId}
            {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "donePage")}
            value={form.donePage}
            readOnly={locked}
            placeholder="https://app.example.com/home"
            spellCheck={false}
            onChange={(event) => edit({ donePage: event.currentTarget.value })}
          />
        }
        regexBox={
          <Checkbox
            id={doneRegexId}
            {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "doneRegex")}
            checked={form.doneRegex}
            disabled={locked}
            onCheckedChange={(value) => edit({ doneRegex: value === true })}
          />
        }
      />
      <PatternField
        label="Needs sign-in"
        fieldId={needsId}
        regexId={needsRegexId}
        regexLabel="Regular expressions (each matches the whole address)"
        hint={listHint(form.needsRegex, "")}
        field={
          <Textarea
            id={needsId}
            {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "needsPages")}
            value={form.needsPages}
            readOnly={locked}
            rows={3}
            placeholder={"https://sso.example.com/signin\nhttps://sso.example.com/remediate"}
            spellCheck={false}
            onChange={(event) => edit({ needsPages: event.currentTarget.value })}
          />
        }
        regexBox={
          <Checkbox
            id={needsRegexId}
            {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "needsRegex")}
            checked={form.needsRegex}
            disabled={locked}
            onCheckedChange={(value) => edit({ needsRegex: value === true })}
          />
        }
      />
      <PatternField
        label="Needs sign-in until the first sign-in"
        fieldId={firstId}
        regexId={firstRegexId}
        regexLabel="Regular expressions (each matches the whole address)"
        hint={listHint(
          form.firstRegex,
          ", until the browser has been signed in once, such as an identity provider's page",
        )}
        field={
          <Textarea
            id={firstId}
            {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "firstPages")}
            value={form.firstPages}
            readOnly={locked}
            rows={2}
            placeholder="https://idp.example.com/"
            spellCheck={false}
            onChange={(event) => edit({ firstPages: event.currentTarget.value })}
          />
        }
        regexBox={
          <Checkbox
            id={firstRegexId}
            {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "firstRegex")}
            checked={form.firstRegex}
            disabled={locked}
            onCheckedChange={(value) => edit({ firstRegex: value === true })}
          />
        }
      />
      <div className="flex flex-col gap-1.5">
        <label htmlFor={copyDomainsId} className="font-medium text-sm">
          Sites to copy from your Chrome
        </label>
        <Textarea
          id={copyDomainsId}
          {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "copyDomains")}
          value={form.copyDomains}
          readOnly={sitesLocked}
          rows={3}
          placeholder={"example.com\ndocs.example.org"}
          spellCheck={false}
          onChange={(event) => edit({ copyDomains: event.currentTarget.value })}
        />
        <p className="text-muted-foreground text-xs">
          One site per line, like example.com. The Chrome browser tab&apos;s Add sign-ins… &gt; Copy
          from my Chrome starts with these.
        </p>
      </div>
      {!readOnly && (
        <div className="flex items-center gap-3">
          <Button
            size="sm"
            {...settingsControlProps(CHROME_BROWSER_PROFILE_SETUP_ENTRY, "save")}
            disabled={busy || offline}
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
