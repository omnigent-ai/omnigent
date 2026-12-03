// Applies the native iOS shell's reported bar footprints to the inset CSS
// variables the layout consumes.
//
// The iOS shell pushes the pixel height of its floating server switcher (top)
// and chat/terminal bar (bottom) over the bridge — the one piece of the inset
// system that CSS/JS cannot compute on its own. This module writes those onto
// `--omnigent-native-top-bar` / `--omnigent-native-bottom-bar`; index.css folds
// them (together with the web-owned visibility flags and `env(safe-area-*)`)
// into `--omnigent-inset-top` / `--omnigent-inset-bottom`, which `<PageScroll>`
// and the scoped iOS rules read.
//
// It also mirrors UIKit's safe area onto `--omnigent-ios-safe-area-*` (max()ed with env()).
//
// No-op off the iOS shell: the size vars keep their `0px` defaults, so the same
// inset variables resolve to plain `env(safe-area-*)` (browser, Electron).

import { onNativeInsets, onNativeSafeAreaInsets } from "@/lib/nativeBridge";

const SAFE_AREA_SIDES = ["top", "right", "bottom", "left"] as const;

/**
 * Start mirroring native bar footprints into the inset CSS variables. Call once
 * at app startup. Returns a cleanup that unsubscribes and clears the variables.
 */
export function initNativeInsets(): () => void {
  const root = document.documentElement.style;
  const stopBars = onNativeInsets(({ topBar, bottomBar }) => {
    root.setProperty("--omnigent-native-top-bar", `${topBar}px`);
    root.setProperty("--omnigent-native-bottom-bar", `${bottomBar}px`);
  });
  const stopSafeArea = onNativeSafeAreaInsets((insets) => {
    for (const side of SAFE_AREA_SIDES) {
      root.setProperty(`--omnigent-ios-safe-area-${side}`, `${insets[side]}px`);
    }
  });
  return () => {
    stopBars();
    stopSafeArea();
    root.removeProperty("--omnigent-native-top-bar");
    root.removeProperty("--omnigent-native-bottom-bar");
    for (const side of SAFE_AREA_SIDES) root.removeProperty(`--omnigent-ios-safe-area-${side}`);
  };
}
