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
import { navigableStartUrl } from "./chromeBrowserProtocol";

const INVALID_START_PAGE = "Enter an http:// or https:// address.";

/** A way the dialog adds sign-ins to the host's Chrome. */
type SignInMethod = "window";

interface SignInChoice {
  method: SignInMethod;
  title: string;
  description: string;
}

/** The choices, in the order shown; the first is picked when the dialog opens. */
const SIGN_IN_CHOICES: readonly SignInChoice[] = [
  {
    method: "window",
    title: "Sign in in a Chrome window",
    description: "For work-account sign-in, or sites you're not signed in to yet.",
  },
];

export interface ChromeBrowserAddSignInsDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The tab's current page, filled in as the window's start page when the dialog opens. */
  currentUrl: string;
  /** A start call is in flight. */
  busy: boolean;
  /** Why the last start didn't work. */
  error: string | null;
  /** Open the sign-in window at *startUrl*. */
  onOpenWindow: (startUrl: string) => void;
}

export function ChromeBrowserAddSignInsDialog({
  open,
  onOpenChange,
  currentUrl,
  busy,
  error,
  onOpenWindow,
}: ChromeBrowserAddSignInsDialogProps) {
  return (
    <Dialog open={open} onOpenChange={(next) => !busy && onOpenChange(next)}>
      <DialogContent>
        {/* Mounted per opening, so it starts from the page shown then. */}
        <AddSignInsForm
          initialUrl={navigableStartUrl(currentUrl) ?? ""}
          busy={busy}
          error={error}
          onCancel={() => onOpenChange(false)}
          onOpenWindow={onOpenWindow}
        />
      </DialogContent>
    </Dialog>
  );
}

function AddSignInsForm({
  initialUrl,
  busy,
  error,
  onCancel,
  onOpenWindow,
}: {
  initialUrl: string;
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onOpenWindow: (startUrl: string) => void;
}) {
  const choiceId = useId();
  const fieldId = useId();
  const hintId = useId();
  const errorId = useId();
  const [method, setMethod] = useState<SignInMethod>(SIGN_IN_CHOICES[0].method);
  const [startUrl, setStartUrl] = useState(initialUrl);
  const [invalid, setInvalid] = useState(false);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (method !== "window") return;
    const url = navigableStartUrl(startUrl);
    setInvalid(url === null);
    if (url !== null) onOpenWindow(url);
  };

  const shownError = invalid ? INVALID_START_PAGE : error;
  return (
    <form onSubmit={submit} noValidate className="flex flex-col gap-4">
      <DialogHeader>
        <DialogTitle>Add sign-ins</DialogTitle>
        <DialogDescription>
          Sign this host&apos;s Chrome in to sites, so this tab and agents can use them.
        </DialogDescription>
      </DialogHeader>
      {/* Cards, not tabs, so more ways can be listed above without changing the layout. */}
      <RadioGroup
        aria-label="How to add sign-ins"
        value={method}
        onValueChange={(value) => setMethod(value as SignInMethod)}
      >
        {SIGN_IN_CHOICES.map((choice) => {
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
                <span id={`${id}-title`} className="font-medium text-sm">
                  {choice.title}
                </span>
                <span id={`${id}-description`} className="text-muted-foreground text-xs">
                  {choice.description}
                </span>
              </span>
            </label>
          );
        })}
      </RadioGroup>
      {method === "window" && (
        <>
          <p className="text-muted-foreground text-xs">
            A Chrome window opens on this session&apos;s host so you can sign in. Agents and this
            tab can&apos;t reach Chrome until you finish.
          </p>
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
            Every agent on this host can use this sign-in and act as that account.
          </p>
        </>
      )}
      <DialogFooter>
        <Button type="button" variant="outline" onClick={onCancel} disabled={busy}>
          Cancel
        </Button>
        {method === "window" && (
          <Button type="submit" disabled={busy}>
            Open sign-in window
          </Button>
        )}
      </DialogFooter>
    </form>
  );
}
