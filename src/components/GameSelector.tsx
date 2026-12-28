import { useCallback, useEffect, useId, useRef, useState } from "react";
import type { HistoryGame, HistorySourceFilter } from "../utils/api";
import type { HistoryListStatus, OlderGamesStatus } from "../hooks/useHistoryGames";
import {
  formatShortDate,
  resultClass,
  resultLabel,
} from "./GameSelector.helpers";
import "./GameSelector.css";

interface GameSelectorProps {
  games: HistoryGame[];
  /** Shown in the trigger. It need not be in `games`: the filter can hide it. */
  selectedGame: HistoryGame | null;
  onChange: (sessionId: string) => void;
  /** State of `games`. The popup reports it in place of the list. */
  status: HistoryListStatus;
  source: HistorySourceFilter;
  showSourceFilter: boolean;
  onSourceChange: (source: HistorySourceFilter) => void;
  hasOlder: boolean;
  olderStatus: OlderGamesStatus;
  onLoadOlder: () => void;
  /** Offers the Lichess import in the popup, for layouts without room beside it. */
  onImport?: () => void;
}

const SOURCE_OPTIONS: { value: HistorySourceFilter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "ghostreplay", label: "Ghost Replay" },
  { value: "lichess", label: "Lichess" },
];

const EMPTY_TEXT: Record<HistorySourceFilter, string> = {
  all: "No games yet",
  ghostreplay: "No Ghost Replay games yet",
  lichess: "No Lichess games yet",
};

const isImported = (game: HistoryGame) => game.source === "lichess";

const rowClass = (game: HistoryGame) =>
  `custom-dropdown__row-inner custom-dropdown__row-inner--${resultClass(game.result)}${
    isImported(game) ? " custom-dropdown__row-inner--imported" : ""
  }`;

/** `compact` is the trigger, whose row also has the Lichess link beside it. */
function GameRow({ game, compact }: { game: HistoryGame; compact: boolean }) {
  const result = resultLabel(game.result);
  const rating =
    compact || game.opponent_rating === null ? "" : ` (${game.opponent_rating})`;
  return (
    <>
      {isImported(game) ? (
        <span className="custom-dropdown__result">
          <span className="custom-dropdown__outcome">{`${result} vs `}</span>
          <span className="custom-dropdown__opponent">
            {`${game.opponent_name}${rating}`}
          </span>
        </span>
      ) : (
        <span className="custom-dropdown__result">
          {game.engine_elo === null ? result : `${result} vs ${game.engine_elo}`}
        </span>
      )}
      <span className="custom-dropdown__opening">{game.opening_name ?? "—"}</span>
      {isImported(game) && !compact && (
        <span className="custom-dropdown__source">Lichess</span>
      )}
      <span className="custom-dropdown__date">
        {game.ended_at ? formatShortDate(game.ended_at) : "In progress"}
      </span>
    </>
  );
}

function GameSelector({
  games,
  selectedGame,
  onChange,
  status,
  source,
  showSourceFilter,
  onSourceChange,
  hasOlder,
  olderStatus,
  onLoadOlder,
  onImport,
}: GameSelectorProps) {
  const [open, setOpen] = useState(false);
  // The keyboard-highlighted ("active") option while the popup is open. Separate from
  // the committed selection — navigating does not change the selection until
  // Enter/Space/click confirms it. Null, or a game no longer listed, falls back to the
  // selected game, and to the first row when that is not listed either.
  const [activeId, setActiveId] = useState<string | null>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const activeOptionRef = useRef<HTMLLIElement>(null);
  const listId = useId();

  const selectedId = selectedGame?.session_id ?? null;
  const indexOf = (id: string | null) => games.findIndex((g) => g.session_id === id);
  const activeIndex = Math.max(
    0,
    indexOf(activeId) === -1 ? indexOf(selectedId) : indexOf(activeId),
  );
  const activeGameId = games[activeIndex]?.session_id;

  const close = useCallback(() => setOpen(false), []);

  const openPopup = useCallback(() => {
    setActiveId(null);
    setOpen(true);
  }, []);

  // Click-outside to close (mirrors AnalysisBoard engine-popup pattern).
  useEffect(() => {
    if (!open) return;
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target;
      if (!(target instanceof Node)) return;
      if (containerRef.current?.contains(target)) return;
      close();
    };
    document.addEventListener("pointerdown", handlePointerDown);
    return () => document.removeEventListener("pointerdown", handlePointerDown);
  }, [open, close]);

  // Keep the keyboard-active option visible — focus stays on the trigger, so
  // the list won't auto-scroll without this.
  useEffect(() => {
    if (!open) return;
    // Guard for environments (e.g. jsdom) that don't implement scrollIntoView.
    activeOptionRef.current?.scrollIntoView?.({ block: "nearest" });
  }, [open, activeGameId]);

  // "Load older games" and "Retry" can go away while they have the focus. Take it back,
  // so the keyboard keeps working.
  useEffect(() => {
    if (open && document.activeElement === document.body) triggerRef.current?.focus();
  }, [open, hasOlder, status]);

  const select = useCallback(
    (sessionId: string) => {
      if (sessionId !== selectedId) onChange(sessionId);
      setOpen(false);
      triggerRef.current?.focus();
    },
    [onChange, selectedId],
  );

  const moveActive = (delta: number) => {
    const next = Math.min(games.length - 1, Math.max(0, activeIndex + delta));
    if (games[next]) setActiveId(games[next].session_id);
  };

  const showSource = (next: HistorySourceFilter) => {
    setActiveId(null);
    onSourceChange(next);
  };

  const handleKeyDown = (event: React.KeyboardEvent) => {
    switch (event.key) {
      case "ArrowDown":
        event.preventDefault();
        if (!open) openPopup();
        else moveActive(1);
        break;
      case "ArrowUp":
        event.preventDefault();
        if (!open) openPopup();
        else moveActive(-1);
        break;
      case "Enter":
      case " ":
        event.preventDefault();
        if (!open) {
          openPopup();
        } else if (games[activeIndex]) {
          select(games[activeIndex].session_id);
        }
        break;
    }
  };

  // On the container: Escape also works from the filter and the footer.
  const handleEscape = (event: React.KeyboardEvent) => {
    if (event.key !== "Escape" || !open) return;
    event.preventDefault();
    close();
    triggerRef.current?.focus();
  };

  return (
    <div className="custom-dropdown" ref={containerRef} onKeyDown={handleEscape}>
      <button
        ref={triggerRef}
        type="button"
        className="custom-dropdown__trigger"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open && games.length > 0 ? listId : undefined}
        aria-activedescendant={
          open && games[activeIndex] ? `${listId}-opt-${activeIndex}` : undefined
        }
        onClick={() => (open ? close() : openPopup())}
        onKeyDown={handleKeyDown}
      >
        {selectedGame ? (
          <span className={rowClass(selectedGame)}>
            <GameRow game={selectedGame} compact />
          </span>
        ) : (
          <span className="custom-dropdown__placeholder">Select a game</span>
        )}
        <span className="custom-dropdown__caret" aria-hidden="true">
          {"▾"}
        </span>
      </button>

      {open && (
        // Focusable, so that Safari, which does not focus a clicked button, keeps the
        // focus in here and Escape works.
        <div className="custom-dropdown__popup" tabIndex={-1}>
          {showSourceFilter && (
            <div
              className="custom-dropdown__filter"
              role="group"
              aria-label="Show games from"
            >
              {SOURCE_OPTIONS.map((option) => (
                <button
                  key={option.value}
                  type="button"
                  className="custom-dropdown__filter-button"
                  aria-pressed={source === option.value}
                  onClick={() => {
                    if (source !== option.value) showSource(option.value);
                  }}
                >
                  {option.label}
                </button>
              ))}
            </div>
          )}

          {games.length > 0 ? (
            <ul
              className="custom-dropdown__list"
              id={listId}
              role="listbox"
              aria-label="Games"
              tabIndex={-1}
            >
              {games.map((game, index) => {
                const isSelected = game.session_id === selectedId;
                const isActive = index === activeIndex;
                return (
                  <li
                    key={game.session_id}
                    ref={isActive ? activeOptionRef : undefined}
                    id={`${listId}-opt-${index}`}
                    role="option"
                    aria-selected={isSelected}
                    className={`custom-dropdown__option ${rowClass(game)}${
                      isSelected ? " custom-dropdown__option--selected" : ""
                    }${isActive ? " custom-dropdown__option--active" : ""}`}
                    onClick={() => select(game.session_id)}
                    onMouseEnter={() => setActiveId(game.session_id)}
                  >
                    <GameRow game={game} compact={false} />
                  </li>
                );
              })}
            </ul>
          ) : (
            <p className="custom-dropdown__message" role="status">
              {status === "loading" && "Loading games\u2026"}
              {status === "error" && "Couldn\u2019t load the games."}
              {status === "ready" && EMPTY_TEXT[source]}
            </p>
          )}

          {status === "error" && (
            <div className="custom-dropdown__footer">
              <button
                type="button"
                className="custom-dropdown__footer-button"
                onClick={() => showSource(source)}
              >
                Retry
              </button>
            </div>
          )}

          {(hasOlder || onImport) && (
            <div className="custom-dropdown__footer">
              {hasOlder && olderStatus === "error" && (
                <p className="custom-dropdown__message" role="status">
                  Couldn{"\u2019"}t load older games.
                </p>
              )}
              {hasOlder && (
                // aria-disabled, because disabled would drop the focus.
                <button
                  type="button"
                  className="custom-dropdown__footer-button"
                  aria-disabled={olderStatus === "loading"}
                  onClick={() => {
                    if (olderStatus !== "loading") onLoadOlder();
                  }}
                >
                  {olderStatus === "loading" && "Loading\u2026"}
                  {olderStatus === "error" && "Retry"}
                  {olderStatus === "idle" && "Load older games"}
                </button>
              )}
              {onImport && (
                <button
                  type="button"
                  className="custom-dropdown__footer-button"
                  onClick={() => {
                    close();
                    // This button goes away; the dialog gives the focus back to the trigger.
                    triggerRef.current?.focus();
                    onImport();
                  }}
                >
                  Import from Lichess
                </button>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export default GameSelector;
