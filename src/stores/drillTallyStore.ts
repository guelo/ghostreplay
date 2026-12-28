import { create } from "zustand";

/**
 * "This session": clears since the page was loaded, across every drill and opening. It
 * is separate from the game store because a new drill resets that one. A reload starts
 * it again, and it only ever grows.
 */
type DrillTallyState = {
  cleared: number;
  /** How many of those were the first clear ever. */
  firsts: number;
  counted: ReadonlySet<string>;
  /** Count one variation once per drill, however often its save is reported. */
  count: (sessionId: string, positionFen: string, isFirst: boolean) => void;
};

export const useDrillTallyStore = create<DrillTallyState>((set) => ({
  cleared: 0,
  firsts: 0,
  counted: new Set(),
  count: (sessionId, positionFen, isFirst) =>
    set((state) => {
      const key = `${sessionId}|${positionFen}`;
      if (state.counted.has(key)) return {};
      return {
        cleared: state.cleared + 1,
        firsts: state.firsts + (isFirst ? 1 : 0),
        counted: new Set(state.counted).add(key),
      };
    }),
}));
