/** The Chrome browser menu's "Add sign-ins…" dialog: pick how to add sign-ins, then do it. */

import { TriangleAlertIcon } from "lucide-react";
import { type FormEvent, useId, useState } from "react";
import { Label } from "@/components/scheduled/Label";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import {
  CopyFromChromeChoice,
  PINNED_FOOTER_CLASS,
  type SignInsPlace,
} from "./ChromeBrowserCopyFromChrome";
import { navigableStartUrl } from "./chromeBrowserProtocol";
import type { CopySignInsResult, CopySites } from "./chromeBrowserSetupApi";

const INVALID_START_PAGE = "Enter an http:// or https:// address.";
// The choices and their fields scroll when the dialog is taller than the viewport.
const DIALOG_BODY_CLASS = "-mx-1 flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-1";

const WINDOW_TEXT: Record<SignInsPlace, { description: string; explain: string; warning: string }> =
  {
    host: {
      description: "Sign this host's Chrome in to sites, so this tab and agents can use them.",
      explain:
        "A Chrome window opens on this session's host so you can sign in. Agents and this tab can't reach Chrome until you finish.",
      warning: "Every agent on this host can use this sign-in and act as that account.",
    },
    mac: {
      description:
        "Sign your Mac's Chrome in to sites, so this tab and the agents you allow can use them.",
      explain:
        "A Chrome window opens on this Mac so you can sign in. Close it when you're done; agents and this tab can't reach Chrome until then.",
      warning:
        "Every session you let use your Mac's Chrome can use this sign-in and act as that account.",
    },
  };

/** A way the dialog adds sign-ins to the host's Chrome. */
export type SignInMethod = "copy" | "window";

interface SignInChoice {
  method: SignInMethod;
  title: string;
  description: string;
  recommended?: boolean;
}

/** The choices, in the order shown; the first the host offers is picked when the dialog opens. */
const SIGN_IN_CHOICES: readonly SignInChoice[] = [
  {
    method: "copy",
    title: "Import from Chrome",
    description: "Bring your sign-ins over from your everyday Chrome.",
    recommended: true,
  },
  {
    method: "window",
    title: "Sign in in a Chrome window",
    description: "For work-account sign-in, or sites you're not signed in to yet.",
  },
];

export interface ChromeBrowserAddSignInsDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The tab's current page: the window's start page, and the site suggested for copying. */
  currentUrl: string;
  /** A start call is in flight. */
  busy: boolean;
  /** Why the last start didn't work. */
  error: string | null;
  /** Whether the host can open a sign-in window. */
  windowAvailable: boolean;
  /** Whether the host can copy cookies from the owner's everyday Chrome. */
  copyAvailable: boolean;
  /** Import can take every site; an older host or shell takes chosen ones only. */
  allSitesAvailable?: boolean;
  /** The choice picked when the dialog opens; the first offered when absent. */
  initialMethod?: SignInMethod;
  /** What a copy would use, or why it can't run; null while the host is asked. */
  copyPreview: CopySignInsResult | null;
  /** Open the sign-in window at *startUrl*. */
  onOpenWindow: (startUrl: string) => void;
  /** Copy the cookies of *domains* from the owner's everyday Chrome. */
  onCopy: (sites: CopySites) => void;
  /** Where the sign-ins go: the host's Chrome, unless the tab shows the desktop's Mac Chrome. */
  place?: SignInsPlace;
}

export function ChromeBrowserAddSignInsDialog({
  open,
  onOpenChange,
  currentUrl,
  busy,
  error,
  windowAvailable,
  copyAvailable,
  allSitesAvailable = false,
  initialMethod,
  copyPreview,
  onOpenWindow,
  onCopy,
  place = "host",
}: ChromeBrowserAddSignInsDialogProps) {
  const choices = SIGN_IN_CHOICES.filter((choice) =>
    choice.method === "copy" ? copyAvailable : windowAvailable,
  );
  return (
    <Dialog open={open} onOpenChange={(next) => !busy && onOpenChange(next)}>
      {/* Capped to the viewport: the body scrolls between the title and the buttons. */}
      <DialogContent className="flex max-h-[85dvh] flex-col overflow-hidden">
        {/* Mounted per opening, so it starts from the page shown then. */}
        {choices.length > 0 && (
          <AddSignInsForm
            choices={choices}
            initialMethod={
              choices.find((choice) => choice.method === initialMethod)?.method ?? choices[0].method
            }
            currentUrl={currentUrl}
            busy={busy}
            error={error}
            copyPreview={copyPreview}
            allSitesAvailable={allSitesAvailable}
            place={place}
            onCancel={() => onOpenChange(false)}
            onOpenWindow={onOpenWindow}
            onCopy={onCopy}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}

function AddSignInsForm({
  choices,
  initialMethod,
  currentUrl,
  busy,
  error,
  copyPreview,
  allSitesAvailable,
  place,
  onCancel,
  onOpenWindow,
  onCopy,
}: {
  choices: readonly SignInChoice[];
  initialMethod: SignInMethod;
  currentUrl: string;
  busy: boolean;
  error: string | null;
  copyPreview: CopySignInsResult | null;
  allSitesAvailable: boolean;
  place: SignInsPlace;
  onCancel: () => void;
  onOpenWindow: (startUrl: string) => void;
  onCopy: (sites: CopySites) => void;
}) {
  const choiceId = useId();
  const fieldId = useId();
  const hintId = useId();
  const errorId = useId();
  const [method, setMethod] = useState<SignInMethod>(initialMethod);
  const [startUrl, setStartUrl] = useState(navigableStartUrl(currentUrl) ?? "");
  const [invalid, setInvalid] = useState(false);
  const windowOffered = choices.some((choice) => choice.method === "window");

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const url = navigableStartUrl(startUrl);
    setInvalid(url === null);
    if (url !== null) onOpenWindow(url);
  };

  const shownError = invalid ? INVALID_START_PAGE : error;
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4">
      <DialogHeader className="shrink-0">
        <DialogTitle>Add sign-ins</DialogTitle>
        <DialogDescription>{WINDOW_TEXT[place].description}</DialogDescription>
      </DialogHeader>
      <div data-dialog-body className={DIALOG_BODY_CLASS}>
        {/* Cards, not tabs, so more ways can be listed above without changing the layout. */}
        <RadioGroup
          aria-label="How to add sign-ins"
          value={method}
          onValueChange={(value) => setMethod(value as SignInMethod)}
        >
          {choices.map((choice) => {
            const id = `${choiceId}-${choice.method}`;
            return (
              <label
                key={choice.method}
                htmlFor={id}
                className="flex cursor-pointer items-start gap-3 rounded-lg border border-border p-3 has-[[data-state=checked]]:border-primary has-[[data-state=checked]]:bg-muted/50"
              >
                <RadioGroupItem
                  id={id}
                  value={choice.method}
                  aria-labelledby={`${id}-title`}
                  aria-describedby={`${id}-description`}
                  className="mt-0.5"
                />
                <span className="flex flex-col gap-0.5">
                  <span id={`${id}-title`} className="flex items-center gap-2 font-medium text-sm">
                    {choice.title}
                    {/* A space, so the accessible name reads "… Chrome Recommended". */}
                    {choice.recommended && " "}
                    {choice.recommended && (
                      <span className="rounded bg-primary/10 px-1.5 py-0.5 font-normal text-primary text-xs">
                        Recommended
                      </span>
                    )}
                  </span>
                  <span id={`${id}-description`} className="text-muted-foreground text-xs">
                    {choice.description}
                  </span>
                </span>
              </label>
            );
          })}
        </RadioGroup>
        {method === "copy" && (
          <CopyFromChromeChoice
            preview={copyPreview}
            allSitesAvailable={allSitesAvailable}
            place={place}
            currentUrl={currentUrl}
            onCancel={onCancel}
            onCopy={onCopy}
            onUseWindow={windowOffered ? () => setMethod("window") : undefined}
          />
        )}
        {method === "window" && (
          <form onSubmit={submit} noValidate className="flex flex-col gap-4">
            <p className="text-muted-foreground text-xs">{WINDOW_TEXT[place].explain}</p>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor={fieldId}>Start page</Label>
              <Input
                id={fieldId}
                type="url"
                value={startUrl}
                onChange={(event) => {
                  setStartUrl(event.currentTarget.value);
                  setInvalid(false);
                }}
                placeholder="https://sso.example.com/"
                spellCheck={false}
                autoCorrect="off"
                autoCapitalize="off"
                autoFocus
                aria-invalid={invalid}
                aria-describedby={shownError === null ? hintId : `${hintId} ${errorId}`}
              />
              <p id={hintId} className="text-muted-foreground text-xs">
                Filled in with the current page. Use your sign-in page if this one keeps refusing.
              </p>
              {shownError !== null && (
                <p id={errorId} role="alert" className="text-destructive text-xs">
                  {shownError}
                </p>
              )}
            </div>
            <p className="flex items-start gap-2 rounded-lg border border-warning/40 bg-warning/10 px-3 py-2 text-xs">
              <TriangleAlertIcon aria-hidden className="mt-px size-3.5 shrink-0 text-warning" />
              {WINDOW_TEXT[place].warning}
            </p>
            <DialogFooter className={PINNED_FOOTER_CLASS}>
              <Button type="button" variant="outline" onClick={onCancel} disabled={busy}>
                Cancel
              </Button>
              <Button type="submit" disabled={busy}>
                Open sign-in window
              </Button>
            </DialogFooter>
          </form>
        )}
      </div>
    </div>
  );
}
