import { render, renderHook } from "@testing-library/react";
import { expect, it } from "vitest";

import { AppShellExtensionOverlays, useTranscriptBanners } from "@/shell/extensionSlots";

it("renders no app-wide overlays by default", () => {
  const { container } = render(<AppShellExtensionOverlays />);
  expect(container).toBeEmptyDOMElement();
});

it.each([
  [null, false],
  ["c1", true],
])("returns no transcript banners by default (session %s, task preview %s)", (id, tasks) => {
  const { result } = renderHook(() =>
    useTranscriptBanners({ conversationId: id, hasTaskBanner: tasks }),
  );
  expect(result.current).toEqual({ pinned: null, floating: null });
});
