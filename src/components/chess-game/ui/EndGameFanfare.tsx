import { useEffect, useRef, useState } from "react";
import type { EndGameAnnouncement } from "../domain/status";

// Shared timing constants — also imported by tests so assertions stay in sync
// with the actual animation timeline. Total lifecycle ≈ HOLD + SHRINK.
export const END_GAME_FANFARE_HOLD_MS = 2400;
export const END_GAME_FANFARE_SHRINK_MS = 450;
// The clear card interrupts live play, so it leaves sooner.
export const DRILL_CLEAR_FANFARE_HOLD_MS = 1200;

export type EndGameFanfareTrigger = {
  id: number;
  // Pre-derived copy. The card serves both genuine game ends
  // (deriveEndGameAnnouncement) and drill stops (deriveDrillStopAnnouncement),
  // so the trigger carries finished copy rather than a GameResult (g-kfc6w).
  announcement: EndGameAnnouncement;
};

type EndGameFanfareProps = {
  // Nonce trigger: bump `id` to (re)start the fanfare. A new end mid-display
  // restarts the window cleanly.
  trigger: EndGameFanfareTrigger | null;
  // Called when the fanfare finishes (auto-dismiss or click-skip). Receives the
  // id it closed so the parent only clears the trigger if it still matches.
  onDone: (id: number) => void;
};

type Phase = "hidden" | "show" | "shrink";

/**
 * Brief, dramatic card shown centered over the board when a game genuinely ends
 * (g-8079), a drill stops on a bad/off-route move (g-kfc6w), or a player clears a
 * drill target for the first time. Models
 * SrsFailSpotlight's phase machine — scale-in → hold → shrink-out,
 * click-to-skip — but as a plain board-area overlay (no portal / no clip-path
 * measurement). The caller decides what the card says; see
 * deriveEndGameAnnouncement / deriveDrillStopAnnouncement.
 */
const EndGameFanfare = ({ trigger, onDone }: EndGameFanfareProps) => {
  const [phase, setPhase] = useState<Phase>("hidden");
  const triggerId = trigger?.id ?? null;
  const isDrillClear = trigger?.announcement.outcome === "drill-clear";
  const holdMs = isDrillClear
    ? DRILL_CLEAR_FANFARE_HOLD_MS
    : END_GAME_FANFARE_HOLD_MS;
  const onDoneRef = useRef(onDone);
  useEffect(() => {
    onDoneRef.current = onDone;
  }, [onDone]);

  // Start / restart on a new trigger id: enter the hold phase and schedule the
  // hold -> shrink hop.
  useEffect(() => {
    if (triggerId === null) {
      return;
    }
    // This sync setState is intentional — the fanfare restarts on an external
    // nonce, not on React-derived state.
    /* eslint-disable-next-line react-hooks/set-state-in-effect */
    setPhase("show");
    const holdTimer = window.setTimeout(
      // Only advance from the hold phase. A click-skip (or a completed dismiss)
      // has already moved us to shrink/hidden; this effect is keyed on triggerId
      // and never re-runs on that phase change, so the timer survives. The guard
      // stops it from re-entering shrink — otherwise a stable-trigger parent
      // (e.g. BoardStage's default no-op onDone, which never clears the trigger)
      // would see the overlay flash back and onDone fire a second time.
      () => setPhase((p) => (p === "show" ? "shrink" : p)),
      holdMs,
    );
    return () => window.clearTimeout(holdTimer);
  }, [triggerId, holdMs]);

  // Once shrinking, unmount after the shrink animation and notify the parent.
  useEffect(() => {
    if (phase !== "shrink" || triggerId === null) {
      return;
    }
    const id = triggerId;
    const killTimer = window.setTimeout(() => {
      setPhase("hidden");
      onDoneRef.current(id);
    }, END_GAME_FANFARE_SHRINK_MS);
    return () => window.clearTimeout(killTimer);
  }, [phase, triggerId]);

  if (phase === "hidden" || !trigger) {
    return null;
  }

  const { outcome, headline, reason } = trigger.announcement;
  const shrinking = phase === "shrink";
  const skip = () => setPhase("shrink");
  const innerClass = `end-game-fanfare__inner${shrinking ? " end-game-fanfare__inner--shrink" : ""}`;
  const copy = (
    <>
      <span className="end-game-fanfare__headline">{headline}</span>
      <span className="end-game-fanfare__reason">{reason}</span>
    </>
  );

  // The drill is still being played: no button to focus and nothing to click. The
  // stylesheet takes the whole card out of hit-testing so moves go to the board.
  if (isDrillClear) {
    return (
      <div
        className={`end-game-fanfare end-game-fanfare--drill-clear${shrinking ? " end-game-fanfare--shrink" : ""}`}
        role="status"
        aria-live="polite"
      >
        <div className={innerClass}>{copy}</div>
      </div>
    );
  }

  return (
    // The outer div is the live region (announces the result once on appear) and
    // the mouse "click anywhere to dismiss" surface. The inner card is a real
    // <button> so dismissal has a focus + native keyboard path (Enter/Space),
    // not mouse-only — while the button's text (not an aria-label) stays the
    // announced content so the polite live region still reads the outcome.
    <div
      className={`end-game-fanfare end-game-fanfare--${outcome}${shrinking ? " end-game-fanfare--shrink" : ""}`}
      onClick={skip}
      role="status"
      aria-live="polite"
    >
      <button
        type="button"
        className={innerClass}
        onClick={skip}
      >
        {copy}
      </button>
    </div>
  );
};

export default EndGameFanfare;
