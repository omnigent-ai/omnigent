/** The Chrome browser menu's "Sign in to this browser…" dialog: pick a start page, then open the window. */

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
import { navigableStartUrl } from "./chromeBrowserProtocol";

const INVALID_START_PAGE = "Enter an http:// or https:// address.";

export interface ChromeBrowserSignInDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The tab's current page, filled in when the dialog opens. */
  currentUrl: string;
  /** A start call is in flight. */
  busy: boolean;
  /** Why the last start didn't work. */
  error: string | null;
  onSubmit: (startUrl: string) => void;
}

export function ChromeBrowserSignInDialog({
  open,
  onOpenChange,
  currentUrl,
  busy,
  error,
  onSubmit,
}: ChromeBrowserSignInDialogProps) {
  return (
    <Dialog open={open} onOpenChange={(next) => !busy && onOpenChange(next)}>
      <DialogContent>
        {/* Mounted per opening, so it starts from the page shown then. */}
        <SignInForm
          initialUrl={navigableStartUrl(currentUrl) ?? ""}
          busy={busy}
          error={error}
          onCancel={() => onOpenChange(false)}
          onSubmit={onSubmit}
        />
      </DialogContent>
    </Dialog>
  );
}

function SignInForm({
  initialUrl,
  busy,
  error,
  onCancel,
  onSubmit,
}: {
  initialUrl: string;
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onSubmit: (startUrl: string) => void;
}) {
  const fieldId = useId();
  const hintId = useId();
  const errorId = useId();
  const [startUrl, setStartUrl] = useState(initialUrl);
  const [invalid, setInvalid] = useState(false);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const url = navigableStartUrl(startUrl);
    setInvalid(url === null);
    if (url !== null) onSubmit(url);
  };

  const shownError = invalid ? INVALID_START_PAGE : error;
  return (
    <form onSubmit={submit} noValidate className="flex flex-col gap-4">
      <DialogHeader>
        <DialogTitle>Sign in to this browser</DialogTitle>
        <DialogDescription>
          A Chrome window opens on this session&apos;s host so you can sign in. Agents and this tab
          can&apos;t reach Chrome until you finish.
        </DialogDescription>
      </DialogHeader>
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
      <DialogFooter>
        <Button type="button" variant="outline" onClick={onCancel} disabled={busy}>
          Cancel
        </Button>
        <Button type="submit" disabled={busy}>
          Open sign-in window
        </Button>
      </DialogFooter>
    </form>
  );
}
