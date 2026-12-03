import { TabsApi } from "@a2ui/web_core/catalogs/basic/v1";

import { Tabs as TabsRoot, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

import { createCatalogComponent, renderChild } from "./children";

// A tab is identified by the child it shows; ids are unique on a surface.
const tabKey = (child: string | { id: string; basePath: string }) =>
  typeof child === "string" ? child : `${child.id}:${child.basePath}`;

export const Tabs = createCatalogComponent(TabsApi, ({ props, buildChild }) => (
  <TabsRoot defaultValue="0">
    {/* A strip wider than its container scrolls from its first tab rather than overflowing.
        In the mobile layout it grows to fit 44 px triggers instead of its fixed height. */}
    <TabsList className="max-w-full justify-start overflow-x-auto max-md:h-auto!">
      {props.tabs.map((tab, index) => (
        <TabsTrigger key={tabKey(tab.child)} value={String(index)} className="mobile-touch-target">
          {tab.title}
        </TabsTrigger>
      ))}
    </TabsList>
    {props.tabs.map((tab, index) => (
      <TabsContent key={tabKey(tab.child)} value={String(index)}>
        {renderChild(buildChild, tab.child)}
      </TabsContent>
    ))}
  </TabsRoot>
));
