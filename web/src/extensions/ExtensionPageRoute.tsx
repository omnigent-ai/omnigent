import { DocumentTitle } from "@/lib/documentTitle";
import { Spinner } from "@/components/ui/spinner";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useParams } from "@/lib/routing";
import { NotFoundPage } from "@/pages/NotFoundPage";
import { resolveExtensionPage } from "./catalog";
import { useExtensions, useExtensionsLoading } from "./ExtensionProvider";
import { ExtensionPageHost } from "./ExtensionPageHost";

export function ExtensionPageRoute() {
  const params = useParams<{ extensionId: string; "*": string }>();
  const route = params["*"]?.split("/")[0];
  const extensions = useExtensions();
  const extensionsLoading = useExtensionsLoading();
  const info = useServerInfo();
  const resolved = resolveExtensionPage(extensions, params.extensionId, route);

  // Host methods read server info, so a page must not activate before it loads.
  if (extensionsLoading || (resolved && info === "loading")) {
    return (
      <div className="flex h-full min-h-0 w-full flex-col overflow-hidden pt-14 md:pt-12">
        <div className="flex min-h-0 flex-1 items-center justify-center">
          <Spinner className="size-5 text-muted-foreground" aria-label="Loading extension" />
        </div>
      </div>
    );
  }

  if (!resolved) return <NotFoundPage />;

  return (
    <>
      <DocumentTitle title={resolved.page.title} />
      <ExtensionPageHost resolved={resolved} />
    </>
  );
}
