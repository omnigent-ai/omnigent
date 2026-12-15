import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { getCliServerUrl } from "@/lib/host";
import { ConnectHostInstructions } from "@/shell/NewChatDialog";

/** How to connect a host, for a role that has none online to start on. */
export function ConnectHostDialog({
  open,
  onOpenChange,
  label,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  label?: string;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Connect a host</DialogTitle>
        </DialogHeader>
        <ConnectHostInstructions serverUrl={getCliServerUrl()} label={label} />
      </DialogContent>
    </Dialog>
  );
}
