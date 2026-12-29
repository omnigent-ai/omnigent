import { render, renderHook } from "@testing-library/react";
import { expect, it } from "vitest";

import { AppShellExtensionOverlays, useTranscriptBanners } from "@/shell/extensionSlots";

it("renders no app-wide overlays by default", () => {
  const { container } = render(<AppShellExtensionOverlays />);
  expect(container).toBeEmptyDOMElement();
});

it.each([null, "c1"])("returns no transcript banners by default (session %s)", (id) => {
  const { result } = renderHook(() => useTranscriptBanners({ conversationId: id }));
  expect(result.current).toEqual({ floating: null });
});
