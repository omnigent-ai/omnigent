import { create } from "zustand";

interface PhoneLaneState {
  /** The lane each board shows on a phone, by a key naming the board and its project. */
  lanes: Record<string, string>;
  setLane: (boardKey: string, lane: string) => void;
}

/** A phone's picked board lane, kept per project while the app is open, so coming back restores it. */
export const usePhoneLaneStore = create<PhoneLaneState>((set) => ({
  lanes: {},
  setLane: (boardKey, lane) => set((state) => ({ lanes: { ...state.lanes, [boardKey]: lane } })),
}));
