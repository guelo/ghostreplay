import { useCallback, useEffect, useRef, useState } from "react";
import {
  getScoreExplanation,
  type OpeningPlayerColor,
  type OpeningScoreSnapshot,
  type ScoreExplanation,
} from "../utils/api";

const REBUILD_POLL_MS = 3000;
/** About a minute, far longer than a rebuild normally takes. */
const REBUILD_MAX_POLLS = 20;

export type ScoreExplanationState =
  | { phase: "loading" }
  /** Newer scores are being built. */
  | { phase: "waiting" }
  | { phase: "error" }
  | { phase: "loaded"; explanation: ScoreExplanation };

/**
 * Loads the explanation of one score once `enabled`, and again when newer scores replace
 * `snapshot`. An answer is only returned for the position and snapshot it was requested
 * for, so a late one can never describe another score.
 *
 * Disabling neither cancels a request nor drops its answer. The server finishes the work
 * regardless, so enabling again must not make the player wait for it twice.
 *
 * `onOutdated` is called when the server says that `snapshot` is no longer current.
 */
export function useScoreExplanation(
  enabled: boolean,
  playerColor: OpeningPlayerColor,
  fen: string,
  { modelVersion, batchComputedAt }: OpeningScoreSnapshot,
  onOutdated: () => void,
): { state: ScoreExplanationState; retry: () => void } {
  const [attempt, setAttempt] = useState(0);
  const requestKey = JSON.stringify([
    playerColor,
    fen,
    modelVersion,
    batchComputedAt,
    attempt,
  ]);
  const [result, setResult] = useState<{
    requestKey: string;
    state: ScoreExplanationState;
  } | null>(null);

  const onOutdatedRef = useRef(onOutdated);
  useEffect(() => {
    onOutdatedRef.current = onOutdated;
  }, [onOutdated]);

  const settled = result?.requestKey === requestKey;
  const inFlight = useRef<AbortController | null>(null);

  useEffect(
    () => () => {
      inFlight.current?.abort();
      inFlight.current = null;
    },
    [requestKey],
  );

  useEffect(() => {
    if (!enabled || settled || inFlight.current) return;
    const controller = new AbortController();
    inFlight.current = controller;
    const settle = (state: ScoreExplanationState) => {
      inFlight.current = null;
      setResult({ requestKey, state });
    };
    const ask = async (): Promise<ScoreExplanation> => {
      for (let poll = 0; ; poll += 1) {
        const explanation = await getScoreExplanation(
          { playerColor, fen, modelVersion, batchComputedAt },
          { signal: controller.signal },
        );
        if (controller.signal.aborted || explanation.status !== "rebuilding") {
          return explanation;
        }
        if (poll === REBUILD_MAX_POLLS) {
          return { ...explanation, status: "unavailable" };
        }
        setResult({ requestKey, state: { phase: "waiting" } });
        await new Promise((resolve) => setTimeout(resolve, REBUILD_POLL_MS));
        controller.signal.throwIfAborted();
      }
    };
    ask().then(
      (explanation) => {
        if (controller.signal.aborted) return;
        settle({ phase: "loaded", explanation });
        if (explanation.status === "changed") onOutdatedRef.current();
      },
      () => {
        if (!controller.signal.aborted) settle({ phase: "error" });
      },
    );
  }, [
    enabled,
    settled,
    playerColor,
    fen,
    modelVersion,
    batchComputedAt,
    requestKey,
  ]);

  const retry = useCallback(() => setAttempt((value) => value + 1), []);

  return { state: settled ? result.state : { phase: "loading" }, retry };
}
