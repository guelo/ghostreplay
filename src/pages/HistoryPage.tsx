import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type Ref,
} from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  ApiError,
  fetchAnalysis,
  type LichessRemoval,
  type SessionAnalysis,
  type OpeningLineageItem,
} from "../utils/api";
import AnalysisBoard, { type AnalysisBoardRef } from "../components/AnalysisBoard";
import GameSelector from "../components/GameSelector";
import GameReviewStats from "../components/GameReviewStats";
import GameOpeningLineage from "../components/GameOpeningLineage";
import LichessImportDialog from "../components/LichessImportDialog";
import {
  IMPORT_PROBLEM_TEXT,
  removalNotice,
  removalProblemText,
} from "../components/LichessImportDialog.helpers";
import LichessLink from "../components/LichessLink";
import AccountBoundary from "../components/AccountBoundary";
import AppNav from "../components/AppNav";
import { useAuth } from "../contexts/useAuth";
import { useGameReviewStats } from "../hooks/useGameReviewStats";
import { useHistoryGames } from "../hooks/useHistoryGames";
import { useMediaQuery } from "../hooks/useMediaQuery";
import { useOpeningStreakRecords } from "../hooks/useOpeningStreakRecords";
import { useSessionOpenings } from "../hooks/useSessionOpenings";
import { projectExactBest } from "../utils/projectExactBest";
import {
  problemOf,
  removeLichessImports,
  type LichessImportOutcome,
  type LichessImportProblem,
} from "../services/lichessImport";
import { isSessionAnalysisProcessing } from "../utils/sessionAnalysisStatus";
import { captureEvent } from "../analytics/posthog";
import { lineageDrillSelection } from "../openings/lineageDrill";
import type { DrillSetupNavigation } from "../openings/drillSelection";
import "./HistoryPage.css";

const POLL_INTERVAL_MS = 2000;
const POLL_MAX_ATTEMPTS = 60;

const LoadingGames = () => (
  <p className="history-shell__placeholder">Loading games...</p>
);

type AccountHistoryProps = {
  onImportStart: () => void;
  /** Called after this component is gone: the change of user has replaced it. */
  onImportAccountChanged: () => void;
};

type HistoryContentProps = AccountHistoryProps & {
  /** Imported games are being removed. No import can start, because the end remounts this. */
  removing: boolean;
  /** Answers why the removal failed, or null. */
  onRemoveImports: (
    userId: number,
    username: string,
  ) => Promise<LichessImportProblem | null>;
};

/** One account's games. It remounts when the user changes or removes imported games. */
function HistoryContent({
  onImportStart,
  onImportAccountChanged,
  removing,
  onRemoveImports,
}: HistoryContentProps) {
  const navigate = useNavigate();
  const { user } = useAuth();
  const isNarrow = useMediaQuery("(max-width: 720px)");

  const history = useHistoryGames();
  const { games, selectedGame, selectGame, refreshNewest, showSource } = history;
  const selectedId = selectedGame?.session_id ?? null;
  const [analysis, setAnalysis] = useState<SessionAnalysis | null>(null);
  // True from the start: the first list selects a game, which loads its analysis.
  const [analysisLoading, setAnalysisLoading] = useState(true);
  const [analysisProcessing, setAnalysisProcessing] = useState(false);
  const [analysisError, setAnalysisError] = useState<string | null>(null);
  // Terminal outcome of polling: the payload never completed ('incomplete'), or a poll
  // failed for good after a payload was already in hand ('stale'). Null while polling.
  const [pollOutcome, setPollOutcome] = useState<null | 'incomplete' | 'stale'>(null);
  // Read-only projection of the board's displayed main-line move index (g-m1xc),
  // held here only because the opening-lineage footer is a SIBLING of the board.
  // The board stays the canonical owner of navigation; this is never written by
  // anything but the board's callback. `null` = variation / no game loaded.
  const [displayedMainlineIndex, setDisplayedMainlineIndex] = useState<number | null>(
    null,
  );
  const [importOpen, setImportOpen] = useState(false);
  // More than one when an import is started while a closed one waits for its last upload.
  const [runningImports, setRunningImports] = useState(0);
  // Goes up when an import may have changed the opening scores.
  const [scoresRevision, setScoresRevision] = useState(0);
  const hasPayloadRef = useRef(false);
  const pollCountRef = useRef(0);
  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const mountedRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (!selectedId) return;

    let cancelled = false;
    pollCountRef.current = 0;
    hasPayloadRef.current = false;
    /* eslint-disable react-hooks/set-state-in-effect */
    // Drop the previous game's board cursor so its index can never select a card
    // in the incoming game's lineage before the new board reports its own.
    setDisplayedMainlineIndex(null);
    setPollOutcome(null);
    setAnalysisProcessing(false);
    setAnalysisError(null);
    /* eslint-enable react-hooks/set-state-in-effect */

    const doFetch = () => {
      const fetchPromise = fetchAnalysis(selectedId);
      fetchPromise
        .then((data) => {
          if (cancelled) return;
          hasPayloadRef.current = true;
          setAnalysis(data);
          // Unconditional: a retry after a failed initial fetch would otherwise leave
          // the pane on "Loading analysis..." forever with a payload in hand.
          setAnalysisLoading(false);

          const stillProcessing = isSessionAnalysisProcessing(data);

          if (stillProcessing && pollCountRef.current < POLL_MAX_ATTEMPTS) {
            setAnalysisProcessing(true);
            pollCountRef.current++;
            pollTimerRef.current = setTimeout(() => {
              if (!cancelled) doFetch();
            }, POLL_INTERVAL_MS);
          } else if (!stillProcessing) {
            setAnalysisProcessing(false);
            // The game's row was loaded before its analysis was complete.
            if (pollCountRef.current > 0) refreshNewest();
          } else {
            // Out of attempts on a payload that never completed. Nothing server-side
            // will finish it, so stop claiming it is still processing.
            setAnalysisProcessing(false);
            setPollOutcome('incomplete');
          }
        })
        .catch((err) => {
          if (cancelled) return;

          const isPermanent = err instanceof ApiError && !err.retryable;
          const retriesLeft = pollCountRef.current < POLL_MAX_ATTEMPTS;

          if (!isPermanent && retriesLeft) {
            // Retry window. `analysisProcessing` describes the PAYLOAD, not the request,
            // so it is never set here. With no payload we simply stay in `analysisLoading`;
            // with one, a failed refresh is silent until the retries run out.
            pollCountRef.current++;
            pollTimerRef.current = setTimeout(() => {
              if (!cancelled) doFetch();
            }, POLL_INTERVAL_MS);
            return;
          }

          // Terminal: a permanent ApiError, or transient retries exhausted.
          setAnalysisProcessing(false);
          if (hasPayloadRef.current) {
            // Keep the board up — the last loaded payload is still the best answer.
            setPollOutcome('stale');
            return;
          }
          setAnalysisLoading(false);
          setAnalysisError(isPermanent ? err.message : "Failed to load analysis");
        });
    };

    doFetch();

    return () => {
      cancelled = true;
      if (pollTimerRef.current) {
        clearTimeout(pollTimerRef.current);
        pollTimerRef.current = null;
      }
    };
  }, [selectedId, refreshNewest]);

  // Opening lineage once analysis exists / when its move set grows. Keyed off
  // analysis.moves.length (not selectedId alone) so a one-shot fetch does not
  // return [] while session moves are still arriving. A null sessionId (no moves
  // yet) disables the hook entirely, preserving the zero-move fetch skip. The
  // game is finished here, so only its scores can still change: followUpdates shows
  // the new ones once a rebuild after a played or imported game is done. Not while the
  // dialog runs an import: every read asks for a rebuild, and each chunk changes the scores.
  const analysisMoveCount = analysis?.moves.length ?? 0;
  const {
    lineage: openingLineage,
    startPly: openingStartPly,
    scoreStatus: openingScoreStatus,
    scoresUpdating: openingScoresUpdating,
  } = useSessionOpenings(analysisMoveCount > 0 ? selectedId : null, {
      refetchKey: `${analysisMoveCount}:${scoresRevision}`,
      followUpdates: !(importOpen && runningImports > 0),
    });

  const playerColor = (selectedGame?.player_color as 'white' | 'black') ?? 'white';
  // Keyed by colour alone, so moving between games does not rescan every game.
  const streakRecords = useOpeningStreakRecords(selectedGame ? playerColor : null);
  const handleGameChange = useCallback((id: string) => {
    const game = games.find((g) => g.session_id === id);
    if (game && id !== selectedId) {
      captureEvent("history_game_selected", {
        session_id: id,
        result: game.result,
      });
      setAnalysisLoading(true);
      setAnalysis(null);
      selectGame(game);
    }
  }, [selectedId, games, selectGame]);

  const openImport = () => {
    if (!removing) setImportOpen(true);
  };
  const handleImportStart = () => {
    setRunningImports((count) => count + 1);
    onImportStart();
  };
  const showImported = () => {
    showSource("all");
    setScoresRevision((revision) => revision + 1);
  };
  const handleImportEnd = (outcome: LichessImportOutcome) => {
    // An import can end after the user left the page or the account changed.
    if (!mountedRef.current) return;
    setRunningImports((count) => count - 1);
    if (outcome.uploadAttempted) showImported();
  };
  const closeImport = () => {
    setImportOpen(false);
    // Its last upload may never be answered, so show what is saved by now.
    if (runningImports > 0) showImported();
  };

  const gameSelector = selectedGame ? (
    <div className="game-selector-row">
      <GameSelector
        games={games}
        selectedGame={selectedGame}
        onChange={handleGameChange}
        status={history.status}
        source={history.source}
        showSourceFilter={history.hasImportedGames}
        onSourceChange={showSource}
        hasOlder={history.hasOlder}
        olderStatus={history.olderStatus}
        onLoadOlder={history.loadOlder}
        onImport={isNarrow && !removing ? openImport : undefined}
      />
      {selectedGame.external_url && <LichessLink href={selectedGame.external_url} />}
      <Link to={`/game?id=${selectedId}`} className="game-share-link" aria-label="Open game analysis link">
        &#x1F517;
      </Link>
      {!isNarrow && (
        <button
          type="button"
          className="chess-button game-selector-row__import"
          // Not disabled, because the closing dialog gives the focus back to it.
          aria-disabled={removing}
          onClick={openImport}
        >
          Import from Lichess
        </button>
      )}
    </div>
  ) : null;

  const boardRef = useRef<AnalysisBoardRef>(null);

  const handleSelectRoot = useCallback(
    (item: OpeningLineageItem) => {
      // `item.moves` is the played SAN prefix up to and INCLUDING the crossing
      // move, so its last index is that move's index in `analysis.moves` (same
      // session-move ordering) — a per-crossing index, so a repeated opening root
      // jumps to ITS crossing rather than a first FEN match.
      const idx = item.moves.length - 1;
      const moveCount = analysis?.moves.length ?? 0;
      if (idx >= 0 && idx < moveCount) {
        boardRef.current?.jumpToMove(idx);
      }
    },
    [analysis],
  );

  const handleStartDrill = useCallback(
    (item: OpeningLineageItem, line: string[]) => {
      navigate("/play", {
        state: {
          drillSetup: {
            selection: lineageDrillSelection(item, line),
            playerColor,
          } satisfies DrillSetupNavigation,
        },
      });
    },
    [navigate, playerColor],
  );

  // Mirror the exact-best projection GameAnalysisPage applies at the same seam
  // (g-kfxj, g-22t8.2): a played move equal to the TRUSTED position best is promoted
  // to 'best' (loss 0). Project once here and feed the result to every consumer so the
  // review stats agree with the board on THOSE promotions — the board re-projects
  // internally, so an unprojected stats pane was the only side left disagreeing about
  // them. Board-only re-annotation overlays (`upgraded`) are a separate grain and can
  // still star a move the pane does not count; that is by design, not this seam's job.
  const projectedMoves = useMemo(
    () =>
      analysis
        ? projectExactBest(analysis.moves, analysis.position_analysis)
        : null,
    [analysis],
  );

  const { sideStats, highlightedMoves, handleStatHover, handleStatClick, handleGraphMoveClick, pinnedStat, activeStat } =
    useGameReviewStats({
      selectedId,
      moves: projectedMoves,
      playerColor,
      onJumpToMove: useCallback((index: number) => {
        boardRef.current?.jumpToMove(index);
      }, []),
    });

  // The board's own gate, named once. On narrow screens the game selector is rendered
  // INSIDE the board (as its mobileToolbar), so whenever this is false the pane has to
  // supply the selector itself or there is no way out of a failed game.
  const boardVisible = !analysisLoading && !!analysis && !!sideStats && !!projectedMoves;

  return (
    <>
      {!isNarrow && gameSelector}

      {/* Only the first load, before any game is selected, reports on the page. Later
          list requests report inside the selector and leave the selected game alone. */}
      {!selectedGame && history.status === "loading" && <LoadingGames />}

      {!selectedGame && history.status === "error" && (
        <p className="history-shell__error">{history.error}</p>
      )}

      {!selectedGame && history.status === "ready" && (
        <div className="history-shell__empty">
          <span className="history-shell__empty-icon" aria-hidden="true">
            {"\u2654"}
          </span>
          <p className="history-shell__empty-title">No games played yet</p>
          <p className="history-shell__placeholder">
            Play your first game to start building your history, or import the games
            you played on Lichess.
          </p>
          <Link to="/play" className="chess-button primary">
            Start New Game
          </Link>
          <button type="button" className="chess-button" onClick={openImport}>
            Import from Lichess
          </button>
        </div>
      )}

      {selectedGame && (
        <div className="analysis-pane">
          <div className="analysis-pane__shell">
            {isNarrow && !boardVisible && gameSelector}

            {analysisLoading && (
              <p className="analysis-pane__placeholder">
                Loading analysis...
              </p>
            )}

            {analysisProcessing && (
              <p className="analysis-pane__processing">
                Analysis still processing{"\u2026"}
              </p>
            )}

            {!analysisProcessing && pollOutcome === 'incomplete' && (
              <p className="analysis-pane__notice">
                Analysis incomplete {"\u2014"} some moves were never evaluated
              </p>
            )}

            {!analysisProcessing && pollOutcome === 'stale' && (
              <p className="analysis-pane__notice">
                Couldn{"\u2019"}t refresh {"\u2014"} showing the last loaded result
              </p>
            )}

            {analysisError && (
              <p className="analysis-pane__error">{analysisError}</p>
            )}

            {boardVisible && (
              <AnalysisBoard
                ref={boardRef}
                key={selectedGame.session_id}
                moves={projectedMoves}
                boardOrientation={playerColor}
                opponentName={analysis.opponent_name}
                sessionId={selectedGame.session_id}
                initialMoveIndex={analysis.moves.length > 0 ? 0 : undefined}
                positionAnalysis={analysis.position_analysis}
                highlightedMoves={highlightedMoves}
                onGraphMoveClick={handleGraphMoveClick}
                onDisplayedMainlineIndexChange={setDisplayedMainlineIndex}
                mobileToolbar={isNarrow ? gameSelector : undefined}
                footer={
                  <>
                    <GameReviewStats
                      sideStats={sideStats}
                      activeStat={activeStat}
                      pinnedStat={pinnedStat}
                      totalMoves={analysis.moves.length}
                      accuracy={analysis.summary.accuracy}
                      accuracyPending={analysisProcessing}
                      opponentName={analysis.opponent_name}
                      onStatHover={handleStatHover}
                      onStatClick={handleStatClick}
                    />
                    <GameOpeningLineage
                      playerColor={playerColor}
                      lineage={openingLineage}
                      startPly={openingStartPly}
                      scoreStatus={openingScoreStatus}
                      scoresUpdating={openingScoresUpdating}
                      streakRecords={streakRecords}
                      activeMoveIndex={displayedMainlineIndex}
                      onSelectRoot={handleSelectRoot}
                      onStartDrill={handleStartDrill}
                    />
                  </>
                }
              />
            )}

            {!analysisLoading && !analysis && (
              <div className="analysis-pane__summary">
                <div className="analysis-stat">
                  <span className="analysis-stat__value">{selectedGame.summary.total_moves}</span>
                  <span className="analysis-stat__label">Moves</span>
                </div>
                <div className="analysis-stat">
                  <span className="analysis-stat__value">{selectedGame.summary.blunders}</span>
                  <span className="analysis-stat__label">Blunders</span>
                </div>
                <div className="analysis-stat">
                  <span className="analysis-stat__value">{selectedGame.summary.mistakes}</span>
                  <span className="analysis-stat__label">Mistakes</span>
                </div>
                <div className="analysis-stat">
                  <span className="analysis-stat__value">{selectedGame.summary.inaccuracies}</span>
                  <span className="analysis-stat__label">Inaccuracies</span>
                </div>
                <div className="analysis-stat">
                  <span className="analysis-stat__value">{selectedGame.summary.average_centipawn_loss ?? '—'}</span>
                  <span className="analysis-stat__label">Avg CPL</span>
                </div>
              </div>
            )}
          </div>
        </div>
      )}

      {importOpen && user && (
        <LichessImportDialog
          userId={user.id}
          importRunning={runningImports > 0}
          onStart={handleImportStart}
          onEnd={handleImportEnd}
          onAccountChanged={onImportAccountChanged}
          onRemove={(username) => onRemoveImports(user.id, username)}
          onClose={closeImport}
        />
      )}
    </>
  );
}

type NoticeProps = {
  ref?: Ref<HTMLDivElement>;
  onDismiss?: () => void;
  children: ReactNode;
};

const Notice = ({ ref, onDismiss, children }: NoticeProps) => (
  <div ref={ref} className="history-shell__notice" role="status" tabIndex={-1}>
    <span>{children}</span>
    {onDismiss && (
      <button type="button" className="chess-button" onClick={onDismiss}>
        Dismiss
      </button>
    )}
  </div>
);

type RemovalState =
  | { name: "running" }
  | { name: "done"; removal: LichessRemoval }
  | { name: "failed"; problem: LichessImportProblem };

const removalText = (state: RemovalState): string => {
  switch (state.name) {
    case "running":
      return "Removing the imported games\u2026 You can import again when this is done.";
    case "done":
      return removalNotice(state.removal);
    case "failed":
      return removalProblemText(state.problem);
  }
};

/**
 * Removes imported games, and then loads everything anew: the selected game may be gone,
 * and the list of games never drops one by itself. The removal belongs here and not to the
 * dialog, which can be closed before the answer comes.
 */
function AccountHistory({ onImportStart, onImportAccountChanged }: AccountHistoryProps) {
  const [revision, setRevision] = useState(0);
  const [removal, setRemoval] = useState<RemovalState | null>(null);
  const noticeRef = useRef<HTMLDivElement>(null);
  const removing = removal?.name === "running";
  const removed = removal?.name === "done";

  // The button that opened the dialog is gone, and the focus with it.
  useEffect(() => {
    if (removed) noticeRef.current?.focus();
  }, [removed]);

  const removeImports = async (userId: number, username: string) => {
    setRemoval({ name: "running" });
    try {
      const result = await removeLichessImports(userId, username);
      setRemoval({ name: "done", removal: result });
      setRevision((current) => current + 1);
      return null;
    } catch (error) {
      const problem = problemOf(error);
      setRemoval({ name: "failed", problem });
      return problem;
    }
  };

  return (
    <>
      {removal && (
        <Notice
          ref={noticeRef}
          onDismiss={removing ? undefined : () => setRemoval(null)}
        >
          {removalText(removal)}
        </Notice>
      )}
      <HistoryContent
        key={revision}
        onImportStart={() => {
          setRemoval(null);
          onImportStart();
        }}
        onImportAccountChanged={onImportAccountChanged}
        removing={removing}
        onRemoveImports={removeImports}
      />
    </>
  );
}

function HistoryPage() {
  // Outside the boundary, because the account that was importing is gone.
  const [importCutOff, setImportCutOff] = useState(false);
  return (
    <main className="app-shell history-page">
      <AppNav />

      <div className="constrained-content">
        <section className="history-shell">
          {importCutOff && (
            <Notice onDismiss={() => setImportCutOff(false)}>
              {IMPORT_PROBLEM_TEXT.account_changed}
            </Notice>
          )}
          <AccountBoundary loading={<LoadingGames />}>
            <AccountHistory
              onImportStart={() => setImportCutOff(false)}
              onImportAccountChanged={() => setImportCutOff(true)}
            />
          </AccountBoundary>
        </section>
      </div>
    </main>
  );
}

export default HistoryPage;
