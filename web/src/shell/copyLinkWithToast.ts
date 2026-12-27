import { toast } from "sonner";
import { copyText } from "@/lib/clipboard";

/** Copies a shareable link, showing the link itself when the clipboard refuses. */
export function copyLinkWithToast(url: string) {
  void copyText(url).then(
    () => toast.success("Link copied"),
    () => toast.error("Couldn’t copy the link", { description: url }),
  );
}
