import { useCallback, useEffect, useRef, useState } from "react";
import {
  fetchHistory,
  type HistoryGame,
  type HistorySourceFilter,
} from "../utils/api";

export type HistoryListStatus = "loading" | "ready" | "error";
export type OlderGamesStatus = "idle" | "loading" | "error";

/**
 * Puts a newer first page over the loaded games. Loaded games never go away; a page
 * that shares no game with them is dropped, because joining the two would leave a gap.
 */
function mergeNewestPage(loaded: HistoryGame[], page: HistoryGame[]): HistoryGame[] {
  const inPage = new Set(page.map((game) => game.session_id));
  const rest = loaded.filter((game) => !inPage.has(game.session_id));
  return rest.length === loaded.length ? loaded : [...page, ...rest];
}

/**
 * The game list of the History page and the game selected from it.
 *
 * The selected game is held apart from the list, so a source filter that hides it
 * leaves the board alone. It is null only until the first load answers, or when the
 * player has no games at all.
 */
export function useHistoryGames() {
  const [games, setGames] = useState<HistoryGame[]>([]);
  const [selectedGame, setSelectedGame] = useState<HistoryGame | null>(null);
  const [source, setSource] = useState<HistorySourceFilter>("all");
  const [status, setStatus] = useState<HistoryListStatus>("loading");
  const [error, setError] = useState<string | null>(null);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [olderStatus, setOlderStatus] = useState<OlderGamesStatus>("idle");
  const [hasImportedGames, setHasImportedGames] = useState(false);

  // One per loaded list. Every request for that list carries its signal, and starting
  // another list aborts it, so a late answer can never reach the wrong list.
  const listRef = useRef<{
    source: HistorySourceFilter;
    controller: AbortController;
    loadingOlder: boolean;
  } | null>(null);

  const refreshSelected = useCallback((page: HistoryGame[]) => {
    setSelectedGame(
      (current) =>
        page.find((game) => game.session_id === current?.session_id) ?? current,
    );
  }, []);

  const startList = useCallback(
    (nextSource: HistorySourceFilter) => {
      listRef.current?.controller.abort();
      const controller = new AbortController();
      listRef.current = { source: nextSource, controller, loadingOlder: false };
      const { signal } = controller;
      fetchHistory({ source: nextSource, signal })
        .then((page) => {
          if (signal.aborted) return;
          setGames(page.games);
          setNextCursor(page.next_cursor);
          setHasImportedGames(page.has_imported_games);
          setStatus("ready");
          setSelectedGame((current) => current ?? page.games[0] ?? null);
          refreshSelected(page.games);
        })
        .catch((err) => {
          if (signal.aborted) return;
          setError(err instanceof Error ? err.message : "Failed to load history");
          setStatus("error");
        });
    },
    [refreshSelected],
  );

  useEffect(() => {
    startList("all");
    return () => listRef.current?.controller.abort();
  }, [startList]);

  /** Load the list again from its newest game, with this filter. */
  const showSource = useCallback(
    (nextSource: HistorySourceFilter) => {
      setSource(nextSource);
      setStatus("loading");
      setError(null);
      setGames([]);
      setNextCursor(null);
      setOlderStatus("idle");
      startList(nextSource);
    },
    [startList],
  );

  const loadOlder = useCallback(() => {
    const list = listRef.current;
    if (!list || list.loadingOlder || nextCursor === null) return;
    const { signal } = list.controller;
    list.loadingOlder = true;
    setOlderStatus("loading");
    fetchHistory({ source: list.source, cursor: nextCursor, signal })
      .then((page) => {
        if (signal.aborted) return;
        list.loadingOlder = false;
        setGames((loaded) => [...loaded, ...page.games]);
        setNextCursor(page.next_cursor);
        setHasImportedGames(page.has_imported_games);
        setOlderStatus("idle");
        refreshSelected(page.games);
      })
      .catch(() => {
        if (signal.aborted) return;
        list.loadingOlder = false;
        setOlderStatus("error");
      });
  }, [nextCursor, refreshSelected]);

  /** Update the loaded games from the newest page. A failure changes nothing. */
  const refreshNewest = useCallback(() => {
    const list = listRef.current;
    if (!list) return;
    const { signal } = list.controller;
    fetchHistory({ source: list.source, signal })
      .then((page) => {
        if (signal.aborted) return;
        setGames((loaded) => mergeNewestPage(loaded, page.games));
        setHasImportedGames(page.has_imported_games);
        refreshSelected(page.games);
      })
      .catch(() => {});
  }, [refreshSelected]);

  return {
    games,
    selectedGame,
    selectGame: setSelectedGame,
    source,
    showSource,
    status,
    error,
    hasOlder: nextCursor !== null,
    olderStatus,
    loadOlder,
    hasImportedGames,
    refreshNewest,
  };
}
