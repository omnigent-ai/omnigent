"use client";

import { CheckIcon, ShieldCheckIcon, XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import type { VoiceDelegationReceipt, VoiceDelegationReceiptStatus } from "@/lib/voiceLive";
import { cn } from "@/lib/utils";

export interface DelegationReceiptCardProps {
  receipts: readonly VoiceDelegationReceipt[];
  sessionLabel: string;
  receiptBusyId: string | null;
  onConfirm: (receiptId: string) => void;
  onCancel: (receiptId: string) => void;
}

function receiptStatusBadgeClass(status: VoiceDelegationReceiptStatus): string {
  switch (status) {
    case "completed":
      return "border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300";
    case "failed":
    case "denied":
      return "border-destructive/40 bg-destructive/10 text-destructive";
    case "incomplete":
    case "uncertain":
      return "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300";
    case "cancelled":
      return "border-border bg-muted/50 text-muted-foreground";
    default:
      return "border-border bg-muted/40 text-muted-foreground";
  }
}

function receiptStatusLabel(receipt: VoiceDelegationReceipt): string {
  if (receipt.turn_status && receipt.turn_status !== "unknown" && receipt.status === "accepted") {
    return `${receipt.status} (${receipt.turn_status})`;
  }
  return receipt.status;
}

export function DelegationReceiptCard({
  receipts,
  sessionLabel,
  receiptBusyId,
  onConfirm,
  onCancel,
}: DelegationReceiptCardProps) {
  const pendingReceipts = receipts.filter((r) => r.status === "pending_confirmation");
  const recentReceipts = receipts.filter((r) => r.status !== "pending_confirmation").slice(0, 3);

  return (
    <>
      {pendingReceipts.length > 0 && (
        <div
          aria-live="assertive"
          className="sr-only"
          data-testid="voice-receipt-live-announcement"
        >
          {pendingReceipts.length === 1
            ? `Confirmation required before dispatching voice instruction to ${sessionLabel}.`
            : `${pendingReceipts.length} voice instructions awaiting confirmation for ${sessionLabel}.`}
        </div>
      )}

      {pendingReceipts.map((receipt) => (
        <div
          key={receipt.receipt_id}
          role="alert"
          data-testid={`voice-receipt-confirm-${receipt.receipt_id}`}
          className="mt-1.5 flex flex-wrap items-start justify-between gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-2.5 py-2 text-xs"
        >
          <div className="min-w-0 flex-1">
            <p className="flex items-center gap-1 font-medium text-foreground">
              <ShieldCheckIcon className="size-3.5 text-amber-600 dark:text-amber-400" />
              Confirm dispatch to {sessionLabel}
            </p>
            <pre
              data-testid={`voice-receipt-instruction-${receipt.receipt_id}`}
              className="mt-1 max-h-28 overflow-y-auto whitespace-pre-wrap break-words rounded bg-background/60 p-1.5 font-sans text-xs text-foreground"
            >
              {receipt.instruction}
            </pre>
          </div>
          <div className="flex items-center gap-1.5">
            <Button
              type="button"
              size="sm"
              disabled={!receipt.instruction?.trim() || receiptBusyId === receipt.receipt_id}
              onClick={() => onConfirm(receipt.receipt_id)}
              data-testid={`voice-receipt-approve-${receipt.receipt_id}`}
              className="h-7 px-2.5 text-xs"
            >
              <CheckIcon className="mr-1 size-3" />
              Confirm & dispatch
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={receiptBusyId === receipt.receipt_id}
              onClick={() => onCancel(receipt.receipt_id)}
              data-testid={`voice-receipt-cancel-${receipt.receipt_id}`}
              className="h-7 px-2 text-xs"
            >
              <XIcon className="mr-1 size-3" />
              Cancel
            </Button>
          </div>
        </div>
      ))}

      {recentReceipts.length > 0 && (
        <div className="mt-1.5 flex flex-wrap gap-1" data-testid="voice-receipt-status-list">
          {recentReceipts.map((r) => (
            <span
              key={r.receipt_id}
              data-testid={`voice-receipt-status-${r.receipt_id}`}
              title={r.summary ?? r.message_preview}
              className={cn(
                "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10.5px]",
                receiptStatusBadgeClass(r.status),
              )}
            >
              {receiptStatusLabel(r)}: {r.message_preview.slice(0, 48)}
            </span>
          ))}
        </div>
      )}
    </>
  );
}
