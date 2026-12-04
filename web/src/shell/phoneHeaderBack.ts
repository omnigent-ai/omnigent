import { useEffect } from "react";
import { create } from "zustand";

/** A page's Back action for the phone top bar's left round button, in place of the menu. */
export interface PhoneHeaderBack {
  label: string;
  onBack: () => void;
}

const usePhoneHeaderBackStore = create<{ back: PhoneHeaderBack | null }>(() => ({ back: null }));

/** The Back action a page has set, if any. */
export function usePhoneHeaderBackAction(): PhoneHeaderBack | null {
  return usePhoneHeaderBackStore((state) => state.back);
}

/**
 * While *onBack* is set, the phone top bar's left round button goes back with it, and
 * the page's own corner actions give way to the page's. Clears itself on unmount.
 */
export function usePhoneHeaderBack(label: string, onBack: (() => void) | null): void {
  useEffect(() => {
    if (!onBack) return;
    const back = { label, onBack };
    usePhoneHeaderBackStore.setState({ back });
    return () => {
      // A newer page's Back may have replaced this one already.
      if (usePhoneHeaderBackStore.getState().back === back)
        usePhoneHeaderBackStore.setState({ back: null });
    };
  }, [label, onBack]);
}
