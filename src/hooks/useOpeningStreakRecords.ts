import { useEffect, useState } from "react";
import { fetchOpeningStreakRecords, type OpeningPlayerColor } from "../utils/api";

export type OpeningStreakRecords = ReadonlyMap<string, number>;

/**
 * Saved best streak per opening key for one colour, or null while the records
 * for the current colour and refresh key are unknown (loading or failed).
 *
 * Records loaded under an earlier colour or key are never returned: they may miss
 * the game that changed the key. Pass a null colour to fetch nothing.
 *
 * The server scans every saved game, so change `refreshKey` only when a game's
 * moves have been saved.
 */
export function useOpeningStreakRecords(
  playerColor: OpeningPlayerColor | null,
  refreshKey = "",
): OpeningStreakRecords | null {
  const requestKey = playerColor === null ? null : `${playerColor}:${refreshKey}`;
  const [loaded, setLoaded] = useState<{
    requestKey: string;
    records: OpeningStreakRecords;
  } | null>(null);

  useEffect(() => {
    if (playerColor === null || requestKey === null) return;
    const controller = new AbortController();
    fetchOpeningStreakRecords(playerColor, { signal: controller.signal })
      .then((response) => {
        if (controller.signal.aborted) return;
        setLoaded({ requestKey, records: new Map(Object.entries(response.records)) });
      })
      .catch(() => {
        // The cards show "—"; a missing record is not worth an error message.
      });
    return () => controller.abort();
  }, [playerColor, requestKey]);

  return loaded !== null && loaded.requestKey === requestKey
    ? loaded.records
    : null;
}
