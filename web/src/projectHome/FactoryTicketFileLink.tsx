import { createContext, useContext, useState, type ReactNode } from "react";
import { FileTextIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { LEVEL_READ } from "@/lib/permissionsApi";
import { ProjectFileViewer } from "./ProjectFileViewer";

/** The caller's permission level for the file viewers its ticket links open. */
export const TicketFileLevel = createContext<number>(LEVEL_READ);

/** An attached file by name or preview, which opens in the project file viewer. */
export function FactoryTicketFileLink({
  projectId,
  fileId,
  children,
  imageLabel,
  href,
}: {
  projectId: string;
  fileId: string;
  children: ReactNode;
  imageLabel?: string;
  href?: string;
}) {
  const [open, setOpen] = useState(false);
  const level = useContext(TicketFileLevel);
  return (
    <>
      {href ? (
        <a
          href={href}
          className="wrap-anywhere font-medium text-link underline"
          data-streamdown="link"
          onClick={(event) => {
            if (
              event.button !== 0 ||
              event.ctrlKey ||
              event.metaKey ||
              event.shiftKey ||
              event.altKey
            )
              return;
            event.preventDefault();
            setOpen(true);
          }}
        >
          {children}
        </a>
      ) : imageLabel ? (
        <button
          type="button"
          aria-label={`Open ${imageLabel}`}
          className="max-w-full cursor-zoom-in rounded-lg"
          onClick={() => setOpen(true)}
        >
          {children}
        </button>
      ) : (
        <Button
          type="button"
          variant="link"
          size="sm"
          className="h-auto max-w-full min-w-0 justify-start whitespace-normal"
          onClick={() => setOpen(true)}
        >
          <FileTextIcon aria-hidden />
          <span className="min-w-0 break-all">{children}</span>
        </Button>
      )}
      {open && (
        <ProjectFileViewer
          projectId={projectId}
          fileId={fileId}
          initialAction="view"
          level={level}
          onClose={() => setOpen(false)}
          onDeleted={() => setOpen(false)}
        />
      )}
    </>
  );
}
