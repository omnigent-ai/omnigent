import type { ResolvedExtensionPage } from "./types";
import { useRefreshExtensions } from "./ExtensionProvider";
import { ExtensionFrameHost } from "./ExtensionFrameHost";
import { ExtensionViewHost } from "./ExtensionViewHost";
import { useExtensionHostServices } from "./services/useExtensionHostServices";

export function ExtensionPageHost({ resolved }: { resolved: ResolvedExtensionPage }) {
  const { page } = resolved;
  if (page.frame_path) {
    return <ExtensionFrameHost key={page.id} title={page.title} framePath={page.frame_path} />;
  }
  return <ExtensionBundlePageHost resolved={resolved} />;
}

function ExtensionBundlePageHost({ resolved }: { resolved: ResolvedExtensionPage }) {
  const refresh = useRefreshExtensions();
  const { methods, events } = useExtensionHostServices(resolved.extension);
  return (
    <ExtensionViewHost
      extension={resolved.extension}
      page={resolved.page}
      refresh={refresh}
      methods={methods}
      events={events}
    />
  );
}
