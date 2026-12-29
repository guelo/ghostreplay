import { describe, it, expect, vi, beforeEach, afterEach, beforeAll } from 'vitest';
import { forwardRef, useEffect, useImperativeHandle } from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import HistoryPage from './HistoryPage';
import type { User } from '../contexts/authContextShared';
import { ApiError, type AnalysisMove } from '../utils/api';
import { AUTH_STORAGE_KEYS } from '../contexts/authStorage';
import { allImported, json, lichessGames, ndjson, signInAs } from '../test/lichess';

const setMatchMedia = (matches: boolean) => {
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: vi.fn().mockImplementation((query: string) => ({
      matches,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
};

// Spy on navigation (Start Drill entry point) while keeping the rest of the router.
const mockNavigate = vi.fn();
vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return { ...actual, useNavigate: () => mockNavigate };
});

// jsdom doesn't have matchMedia — stub it for useTouchOnly
beforeAll(() => {
  setMatchMedia(false);
});

// Mock the API module
const mockFetchHistory = vi.fn();
const mockFetchAnalysis = vi.fn();
const mockFetchSessionOpenings = vi.fn();
const mockFetchOpeningStreakRecords = vi.fn();
vi.mock('../utils/api', async () => {
  const actual = await vi.importActual('../utils/api');
  return {
    ...actual,
    fetchHistory: (...args: unknown[]) => mockFetchHistory(...args),
    fetchAnalysis: (...args: unknown[]) => mockFetchAnalysis(...args),
    fetchSessionOpenings: (...args: unknown[]) => mockFetchSessionOpenings(...args),
    fetchOpeningStreakRecords: (...args: unknown[]) => mockFetchOpeningStreakRecords(...args),
  };
});

// Mock AnalysisBoard to avoid pulling in chess rendering. Render the footer so
// the opening lineage block (passed via footer) is exercised. Use forwardRef +
// useImperativeHandle so the HistoryPage ref's jumpToMove is observable. The
// `moves` prop is rendered as data attributes (read back by `boardMoves()`) so a
// projection test cannot pass on the stats pane while the board is still handed
// unprojected moves.
const mockJumpToMove = vi.fn();
// The board's displayed main-line cursor (g-m1xc) is captured rather than
// emitted, so a test drives it explicitly — this mock has no navigation state of
// its own to derive it from.
const displayedIndexChange: {
  current?: (index: number | null) => void;
} = {};
vi.mock('../components/AnalysisBoard', () => ({
  default: forwardRef(
    (
      {
        boardOrientation,
        initialMoveIndex,
        footer,
        mobileToolbar,
        sessionId,
        opponentName,
        moves,
        onDisplayedMainlineIndexChange,
      }: {
        boardOrientation: string;
        initialMoveIndex?: number;
        footer?: React.ReactNode;
        mobileToolbar?: React.ReactNode;
        sessionId?: string;
        opponentName?: string | null;
        moves: AnalysisMove[];
        onDisplayedMainlineIndexChange?: (index: number | null) => void;
      },
      ref: React.Ref<{ jumpToMove: (index: number) => void }>,
    ) => {
      useImperativeHandle(ref, () => ({ jumpToMove: mockJumpToMove }), []);
      useEffect(() => {
        displayedIndexChange.current = onDisplayedMainlineIndexChange;
      }, [onDisplayedMainlineIndexChange]);
      return (
        <div
          data-testid="analysis-board"
          data-orientation={boardOrientation}
          data-initial-move={initialMoveIndex}
          data-session-id={sessionId}
          data-opponent-name={opponentName ?? undefined}
        >
          {moves?.map((move, index) => (
            <span
              key={index}
              data-testid="board-move"
              data-classification={move.classification}
              data-delta={String(move.eval_delta)}
            />
          ))}
          {mobileToolbar}
          {footer}
        </div>
      );
    },
  ),
}));

const auth = vi.hoisted(() => ({
  current: {
    user: { id: 1, username: 'tester', isAnonymous: false } as User | null,
    isLoading: false,
  },
}));
vi.mock('../contexts/useAuth', () => ({ useAuth: () => auth.current }));

// Mock AppNav
vi.mock('../components/AppNav', () => ({
  default: () => <nav data-testid="app-nav" />,
}));

const captureEventMock = vi.fn();
vi.mock('../analytics/posthog', () => ({
  captureEvent: (...args: unknown[]) => captureEventMock(...args),
}));

// Mock react-chessboard so expanding an opening card doesn't pull in real rendering.
vi.mock('react-chessboard', () => ({
  Chessboard: ({ options }: { options: Record<string, unknown> }) => (
    <div data-testid="card-board" data-position={options.position as string} />
  ),
}));

/** Matches projectExactBest's own default — the fen_before of ply 0. */
const STARTING_FEN = 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1';

const HISTORY_RESPONSE = [
  {
    session_id: 'abc-123',
    player_color: 'white',
    result: 'checkmate_win',
    engine_elo: 1500,
    ended_at: '2026-04-20T12:00:00Z',
    opening_name: 'Sicilian Defense',
    summary: { total_moves: 20, blunders: 0, mistakes: 1, inaccuracies: 2, average_centipawn_loss: 15, accuracy: 88 },
  },
];

/** One /api/history answer. */
const historyPage = (games: unknown[], rest: Record<string, unknown> = {}) => ({
  games,
  next_cursor: null,
  has_imported_games: false,
  ...rest,
});

/** A played game with its own opening name, to find its row by. */
const playedGame = (session_id: string, opening_name: string) => ({
  ...HISTORY_RESPONSE[0],
  session_id,
  opening_name,
  source: 'ghostreplay',
  external_url: null,
});

const IMPORTED_GAME = {
  ...HISTORY_RESPONSE[0],
  session_id: 'imp-1',
  result: 'loss',
  engine_elo: null,
  opening_name: 'Italian Game',
  source: 'lichess',
  external_url: 'https://lichess.org/game/abcd1234/white',
  opponent_name: 'some_opponent',
  opponent_rating: 1712,
};

const ANALYSIS_RESPONSE = {
  session_id: 'abc-123',
  player_color: 'white',
  moves: [
    { move_san: 'e4', fen_after: 'rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq e3 0 1' },
    { move_san: 'c5', fen_after: 'rnbqkbnr/pp1ppppp/8/2p5/4P3/8/PPPP1PPP/RNBQKBNR w KQkq c6 0 2' },
    { move_san: 'Nf3', fen_after: 'rnbqkbnr/pp1ppppp/8/2p5/4P3/5N2/PPPP1PPP/RNBQKB1R b KQkq - 1 2' },
  ],
  position_analysis: {},
  is_complete: true,
  // No total_moves: /session/{id}/analysis does not send one (the move list carries it).
  summary: { blunders: 0, mistakes: 0, inaccuracies: 0, average_centipawn_loss: 0, accuracy: 88 },
};

/** An ended game that was never analyzed: no player move has an eval_delta. */
const UNANALYZED_HISTORY_RESPONSE = [
  {
    session_id: 'abc-123',
    player_color: 'white',
    result: 'checkmate_win',
    engine_elo: 1500,
    ended_at: '2026-04-20T12:00:00Z',
    opening_name: 'Sicilian Defense',
    summary: {
      total_moves: 0,
      blunders: 0,
      mistakes: 0,
      inaccuracies: 0,
      average_centipawn_loss: null,
      accuracy: null,
    },
  },
];

/** The value cell sitting next to a given label in the no-analysis summary panel. */
const summaryStat = (label: string): Element => {
  const value = screen.getByText(label).previousElementSibling;
  if (!value) throw new Error(`no value cell for ${label}`);
  return value;
};

describe('HistoryPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setMatchMedia(false);
    displayedIndexChange.current = undefined;
    auth.current = {
      user: { id: 1, username: 'tester', isAnonymous: false },
      isLoading: false,
    };
    mockFetchSessionOpenings.mockResolvedValue({ player_color: 'white', lineage: [], start_ply: 1 });
    mockFetchOpeningStreakRecords.mockResolvedValue({ player_color: 'white', records: {} });
  });

  it('fetches history and analysis, then renders board with initialMoveIndex=0 for non-empty game', async () => {
    mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
    mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByTestId('analysis-board')).toBeInTheDocument();
    });

    expect(mockFetchHistory).toHaveBeenCalled();
    expect(mockFetchAnalysis).toHaveBeenCalledWith('abc-123');
    expect(screen.getByTestId('analysis-board')).toHaveAttribute('data-initial-move', '0');
    // Passes the selected game's session id to the evidence driver.
    expect(screen.getByTestId('analysis-board')).toHaveAttribute('data-session-id', 'abc-123');
  });

  describe('account change', () => {
    const ui = () => (
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );
    const signIn = (id: number) => {
      auth.current = {
        user: { id, username: `user_${id}`, isAnonymous: true },
        isLoading: false,
      };
    };
    const gamesOf = (sessionId: string, opening: string) => [
      { ...HISTORY_RESPONSE[0], session_id: sessionId, opening_name: opening },
    ];

    it('drops the list and selection at sign-out and loads the next account', async () => {
      mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
      mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);
      const { rerender } = render(ui());
      await screen.findByTestId('analysis-board');
      mockFetchHistory.mockClear();
      mockFetchAnalysis.mockClear();

      // Signed out, and the replacement account does not exist yet.
      auth.current = { user: null, isLoading: true };
      rerender(ui());
      expect(screen.queryByTestId('analysis-board')).not.toBeInTheDocument();
      expect(screen.queryByText(/Win vs 1500/)).not.toBeInTheDocument();
      expect(screen.getByText('Loading games...')).toBeInTheDocument();
      expect(mockFetchHistory).not.toHaveBeenCalled();

      mockFetchHistory.mockResolvedValue(historyPage(gamesOf('next-1', 'French Defense')));
      signIn(2);
      rerender(ui());
      expect(await screen.findByTestId('analysis-board')).toHaveAttribute(
        'data-session-id',
        'next-1',
      );
      expect(mockFetchAnalysis).not.toHaveBeenCalledWith('abc-123');
    });

    it("ignores the previous account's late responses", async () => {
      let answerOldHistory: (games: unknown) => void = () => {};
      mockFetchHistory.mockReturnValueOnce(
        new Promise((resolve) => {
          answerOldHistory = resolve;
        }),
      );
      const { rerender } = render(ui());

      mockFetchHistory.mockResolvedValue(historyPage([]));
      signIn(2);
      rerender(ui());
      await screen.findByText('No games played yet');
      await act(async () => answerOldHistory(historyPage(HISTORY_RESPONSE)));

      expect(screen.getByText('No games played yet')).toBeInTheDocument();
      expect(mockFetchAnalysis).not.toHaveBeenCalled();
    });

    it('requests nothing when nobody is signed in', () => {
      auth.current = { user: null, isLoading: false };
      render(ui());

      expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
      expect(mockFetchHistory).not.toHaveBeenCalled();
    });
  });

  it('cycles the board through the player union when the You header is clicked', async () => {
    const user = userEvent.setup();
    mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
    // playerColor = white → player moves at even indices: blunder@0, mistake@2,
    // inaccuracy@4. Union sorted by index = [0, 2, 4].
    mockFetchAnalysis.mockResolvedValue({
      ...ANALYSIS_RESPONSE,
      moves: [
        { move_san: 'e4', fen_after: 'fen0', color: 'white', classification: 'blunder' },
        { move_san: 'c5', fen_after: 'fen1', color: 'black', classification: 'mistake' },
        { move_san: 'Nf3', fen_after: 'fen2', color: 'white', classification: 'mistake' },
        { move_san: 'd6', fen_after: 'fen3', color: 'black', classification: null },
        { move_san: 'd4', fen_after: 'fen4', color: 'white', classification: 'inaccuracy' },
      ],
    });

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    await screen.findByTestId('analysis-board');

    const you = screen.getByRole('button', {
      name: /all of your blunders, mistakes, and inaccuracies/i,
    });
    await user.click(you);
    expect(mockJumpToMove).toHaveBeenLastCalledWith(0);
    await user.click(you);
    expect(mockJumpToMove).toHaveBeenLastCalledWith(2);
  });

  it('captures history_game_selected when a different game is chosen', async () => {
    const user = userEvent.setup();
    const twoGames = [
      HISTORY_RESPONSE[0],
      {
        ...HISTORY_RESPONSE[0],
        session_id: 'def-456',
        result: 'resign',
        opening_name: 'French Defense',
      },
    ];
    mockFetchHistory.mockResolvedValue(historyPage(twoGames));
    mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    // First game auto-selects on load (does not emit a selection event).
    await screen.findByTestId('analysis-board');
    expect(captureEventMock).not.toHaveBeenCalled();

    // Open the dropdown and pick the second game.
    await user.click(screen.getByRole('button', { name: /Win vs 1500/ }));
    await user.click(screen.getAllByRole('option')[1]);

    expect(captureEventMock).toHaveBeenCalledWith('history_game_selected', {
      session_id: 'def-456',
      result: 'resign',
    });
  });

  it('places the game selector inside the analysis board on narrow screens', async () => {
    setMatchMedia(true);
    mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
    mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    const board = await screen.findByTestId('analysis-board');
    const selector = screen.getByRole('button', { name: /Win vs 1500/ });

    expect(board).toContainElement(selector);
    expect(screen.getAllByRole('button', { name: /Win vs 1500/ })).toHaveLength(1);
  });

  it('fetches history and analysis, then renders board without initialMoveIndex for empty game', async () => {
    mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
    mockFetchAnalysis.mockResolvedValue({ ...ANALYSIS_RESPONSE, moves: [] });

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByTestId('analysis-board')).toBeInTheDocument();
    });

    expect(screen.getByTestId('analysis-board')).not.toHaveAttribute('data-initial-move');
  });

  it('fetches and renders the opening lineage once analysis moves arrive', async () => {
    mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
    mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);
    mockFetchSessionOpenings.mockResolvedValue({
      player_color: 'white',
      lineage: [
        {
          opening_key: 'key-ruy',
          opening_name: 'Ruy Lopez',
          opening_family: 'Ruy Lopez',
          eco: 'C60',
          depth: 0,
          score: 72,
          confidence: 0.8,
          coverage: 0.5,
          sample_size: 10,
          game_count: 3,
          path: [],
          moves: ['e4'],
        },
      ],
      start_ply: 1,
    });

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('Ruy Lopez')).toBeInTheDocument();
    });

    expect(mockFetchSessionOpenings).toHaveBeenCalledWith(
      'abc-123',
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(screen.getByRole('region', { name: 'Openings played' })).toBeInTheDocument();
  });

  it('says that the scores are updating and shows the new ones on a tab return', async () => {
    const lineage = (score: number, updating: boolean) => ({
      player_color: 'white',
      lineage: [
        {
          opening_key: 'key-ruy',
          opening_name: 'Ruy Lopez',
          opening_family: 'Ruy Lopez',
          eco: 'C60',
          depth: 0,
          score,
          confidence: 0.8,
          coverage: 0.5,
          sample_size: 10,
          game_count: 3,
          path: [],
          moves: ['e4'],
        },
      ],
      start_ply: 1,
      score_status: 'ready',
      scores_updating: updating,
    });
    mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
    mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);
    mockFetchSessionOpenings.mockResolvedValue(lineage(72, true));
    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );
    expect(await screen.findByText(/updating scores/)).toBeInTheDocument();
    expect(screen.getByText('72')).toBeInTheDocument();

    mockFetchSessionOpenings.mockResolvedValue(lineage(81, false));
    fireEvent.focus(window);
    expect(await screen.findByText('81')).toBeInTheDocument();
    expect(screen.queryByText(/updating scores/)).not.toBeInTheDocument();
  });

  it('clicking an opening chip jumps the board to the matching move index', async () => {
    const user = userEvent.setup();
    mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
    mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);
    mockFetchSessionOpenings.mockResolvedValue({
      player_color: 'white',
      lineage: [
        {
          // moves is the played SAN prefix up to and including the crossing move
          // (3 moves), so the jump targets index moves.length - 1 = 2 (guards
          // against a hardcoded-zero jump).
          opening_key: 'rnbqkbnr/pp1ppppp/8/2p5/4P3/5N2/PPPP1PPP/RNBQKB1R b KQkq - 1 2',
          opening_name: 'Open Game',
          opening_family: 'Open Game',
          eco: 'C20',
          depth: 0,
          score: 60,
          confidence: 0.7,
          coverage: 0.5,
          sample_size: 8,
          game_count: 2,
          path: [],
          moves: ['e4', 'c5', 'Nf3'],
        },
      ],
      start_ply: 1,
    });

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('Open Game')).toBeInTheDocument();
    });

    await user.click(screen.getByRole('button', { name: /Select Open Game/ }));

    expect(mockJumpToMove).toHaveBeenCalledWith(2);
  });

  it('does not jump the board when the crossing move is beyond the loaded analysis', async () => {
    const user = userEvent.setup();
    mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
    // Analysis has only 3 moves loaded...
    mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);
    mockFetchSessionOpenings.mockResolvedValue({
      player_color: 'white',
      lineage: [
        {
          opening_key: 'deep-key',
          opening_name: 'Mystery Line',
          opening_family: 'Mystery',
          eco: null,
          depth: 0,
          score: 40,
          confidence: 0.3,
          coverage: 0.2,
          sample_size: 2,
          game_count: 1,
          path: [],
          // ...but this opening's crossing move is index 4 (5-move prefix), out
          // of range for the 3 loaded analysis moves, so the guard skips the jump.
          moves: ['e4', 'c5', 'Nf3', 'Nc6', 'Bb5'],
        },
      ],
      start_ply: 1,
    });

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('Mystery Line')).toBeInTheDocument();
    });

    await user.click(screen.getByRole('button', { name: /Select Mystery Line/ }));

    expect(mockJumpToMove).not.toHaveBeenCalled();
  });

  // --- Board-driven lineage expansion (g-m1xc) ------------------------------

  /** A lineage entry whose crossing move index is `moves.length - 1`. */
  const lineageItem = (openingKey: string, openingName: string, moves: string[]) => ({
    opening_key: openingKey,
    opening_name: openingName,
    opening_family: openingName,
    eco: null,
    depth: 0,
    score: 60,
    confidence: 0.5,
    coverage: 0.5,
    sample_size: 5,
    game_count: 2,
    path: [],
    moves,
  });

  const expandedCard = () =>
    screen.queryByRole('button', { name: /^Collapse .* details$/ });

  it('expands the lineage card the board is showing, following the board cursor', async () => {
    mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
    mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);
    mockFetchSessionOpenings.mockResolvedValue({
      player_color: 'white',
      lineage: [
        lineageItem('k-open', 'Open Game', ['e4']),
        lineageItem('k-sicilian', 'Sicilian Defense', ['e4', 'c5', 'Nf3']),
      ],
      start_ply: 1,
    });

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('Open Game')).toBeInTheDocument();
    });
    // Nothing is expanded until the board reports where it is.
    expect(expandedCard()).toBeNull();

    // Board on move 0: only the Open Game crossing has been reached.
    act(() => displayedIndexChange.current?.(0));
    expect(
      screen.getByRole('button', { name: 'Collapse Open Game details' }),
    ).toBeInTheDocument();

    // Board on move 2: the deeper crossing takes over — no card was clicked.
    act(() => displayedIndexChange.current?.(2));
    expect(
      screen.getByRole('button', { name: 'Collapse Sicilian Defense details' }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Collapse Open Game details' }),
    ).not.toBeInTheDocument();

    // Rewinding before the first crossing collapses everything.
    act(() => displayedIndexChange.current?.(-1));
    expect(expandedCard()).toBeNull();
  });

  it('collapses the synchronized card when the board enters a variation', async () => {
    mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
    mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);
    mockFetchSessionOpenings.mockResolvedValue({
      player_color: 'white',
      lineage: [lineageItem('k-open', 'Open Game', ['e4'])],
      start_ply: 1,
    });

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('Open Game')).toBeInTheDocument();
    });

    act(() => displayedIndexChange.current?.(0));
    expect(
      screen.getByRole('button', { name: 'Collapse Open Game details' }),
    ).toBeInTheDocument();

    // A hypothetical variation is not part of the played lineage.
    act(() => displayedIndexChange.current?.(null));
    expect(expandedCard()).toBeNull();

    // Returning to the main line restores that move's opening.
    act(() => displayedIndexChange.current?.(0));
    expect(
      screen.getByRole('button', { name: 'Collapse Open Game details' }),
    ).toBeInTheDocument();
  });

  it('does not reuse the previous game\'s board cursor after switching games', async () => {
    const user = userEvent.setup();
    const twoGames = [
      HISTORY_RESPONSE[0],
      { ...HISTORY_RESPONSE[0], session_id: 'def-456', result: 'resign', opening_name: 'French Defense' },
    ];
    mockFetchHistory.mockResolvedValue(historyPage(twoGames));
    mockFetchAnalysis.mockImplementation(async (id: string) => ({
      ...ANALYSIS_RESPONSE,
      session_id: id,
    }));
    mockFetchSessionOpenings.mockImplementation(async (id: string) => ({
      player_color: 'white',
      lineage: [
        id === 'abc-123'
          ? lineageItem('k-open', 'Open Game', ['e4', 'c5', 'Nf3'])
          : // Same crossing index (2) the first game's cursor was left on, so a
            // leaked cursor would expand this card on arrival.
            lineageItem('k-french', 'French Defense', ['e4', 'e6', 'd4']),
      ],
      start_ply: 1,
    }));

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('Open Game')).toBeInTheDocument();
    });
    act(() => displayedIndexChange.current?.(2));
    expect(
      screen.getByRole('button', { name: 'Collapse Open Game details' }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /Win vs 1500/ }));
    await user.click(screen.getAllByRole('option')[1]);

    // Scoped to the lineage: the game selector shows this opening name too.
    await waitFor(() => {
      const lineage = screen.getByRole('region', { name: 'Openings played' });
      expect(within(lineage).getByText('French Defense')).toBeInTheDocument();
    });
    // The new board has not reported a cursor yet, so nothing is expanded.
    expect(expandedCard()).toBeNull();
  });

  it('Start Drill from an opening chip navigates to /play with drillSetup state', async () => {
    const user = userEvent.setup();
    mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
    mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);
    mockFetchSessionOpenings.mockResolvedValue({
      player_color: 'white',
      lineage: [
        {
          opening_key: 'rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq -',
          opening_name: 'Ruy Lopez',
          opening_family: 'Ruy Lopez',
          eco: 'C60',
          depth: 0,
          score: 72,
          confidence: 0.8,
          coverage: 0.5,
          sample_size: 10,
          game_count: 3,
          path: [],
          moves: ['e4'],
        },
      ],
      start_ply: 1,
    });

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('Ruy Lopez')).toBeInTheDocument();
    });

    await user.click(screen.getByRole('button', { name: /Select Ruy Lopez/ }));
    await user.click(screen.getByRole('button', { name: 'Start Drill' }));

    expect(mockNavigate).toHaveBeenCalledWith('/play', {
      state: { drillSetup: { selection: {
        opening: {
          opening_key: 'rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq -',
          opening_name: 'Ruy Lopez', opening_family: 'Ruy Lopez', eco: 'C60', depth: 0,
        },
        line: ['e2e4'], routeMode: 'prefer_line',
      }, playerColor: 'white' } },
    });
  });

  it('does not fetch openings when analysis has no moves (avoids stale-empty race)', async () => {
    mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
    mockFetchAnalysis.mockResolvedValue({ ...ANALYSIS_RESPONSE, moves: [] });

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByTestId('analysis-board')).toBeInTheDocument();
    });

    expect(mockFetchSessionOpenings).not.toHaveBeenCalled();
  });

  it('selecting a different game in the dropdown updates the analysis', async () => {
    const user = userEvent.setup();
    mockFetchHistory.mockResolvedValue(historyPage([
      ...HISTORY_RESPONSE,
      {
        session_id: 'def-456',
        player_color: 'black',
        result: 'draw',
        engine_elo: 1700,
        ended_at: '2026-04-21T12:00:00Z',
        opening_name: 'French Defense',
        summary: { total_moves: 30, blunders: 1, mistakes: 0, inaccuracies: 1, average_centipawn_loss: 18, accuracy: 80 },
      },
    ]));
    mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByTestId('analysis-board')).toBeInTheDocument();
    });
    expect(mockFetchAnalysis).toHaveBeenCalledWith('abc-123');

    await user.click(screen.getByRole('button', { name: /Win vs 1500/ }));
    await user.click(screen.getByText('French Defense'));

    await waitFor(() => {
      expect(mockFetchAnalysis).toHaveBeenCalledWith('def-456');
    });
  });

  it('fetches streak records once per colour, not once per game', async () => {
    const user = userEvent.setup();
    const game = (session_id: string, player_color: string, opening_name: string) => ({
      ...HISTORY_RESPONSE[0],
      session_id,
      player_color,
      opening_name,
    });
    mockFetchHistory.mockResolvedValue(historyPage([
      game('g1', 'white', 'Ruy Lopez'),
      game('g2', 'white', 'Italian Game'),
      game('g3', 'black', 'French Defense'),
    ]));
    mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );
    const select = async (from: RegExp, opening: string, id: string) => {
      await user.click(screen.getByRole('button', { name: from }));
      await user.click(screen.getByText(opening));
      await waitFor(() => expect(mockFetchAnalysis).toHaveBeenCalledWith(id));
    };
    const colours = () => mockFetchOpeningStreakRecords.mock.calls.map(([colour]) => colour);

    await waitFor(() => expect(mockFetchAnalysis).toHaveBeenCalledWith('g1'));
    expect(colours()).toEqual(['white']);

    await select(/vs 1500/, 'Italian Game', 'g2');
    expect(colours()).toEqual(['white']);

    await select(/vs 1500/, 'French Defense', 'g3');
    await waitFor(() => expect(colours()).toEqual(['white', 'black']));
  });

  describe('game list', () => {
    const openSelector = async (user: ReturnType<typeof userEvent.setup>) => {
      await screen.findByTestId('analysis-board');
      await user.click(screen.getByRole('button', { name: /^(Win|Loss) vs/ }));
    };
    const openings = () =>
      screen
        .getAllByRole('option')
        .map((row) => row.querySelector('.custom-dropdown__opening')?.textContent);
    const deferred = () => {
      let resolve: (value: unknown) => void = () => {};
      const promise = new Promise((r) => {
        resolve = r;
      });
      return { promise, resolve };
    };
    const renderPage = () =>
      render(
        <MemoryRouter>
          <HistoryPage />
        </MemoryRouter>,
      );
    const NEW = playedGame('new', 'Ruy Lopez');
    const OLD = playedGame('old', 'French Defense');

    beforeEach(() => {
      mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);
    });

    it('has no source filter for a player without imports', async () => {
      const user = userEvent.setup();
      mockFetchHistory.mockResolvedValue(historyPage([NEW]));
      renderPage();
      await openSelector(user);
      expect(screen.queryByRole('group', { name: 'Show games from' })).toBeNull();
      expect(screen.queryByRole('link', { name: 'View this game on Lichess' })).toBeNull();
    });

    it('filters the list and leaves the selected game on the board', async () => {
      const user = userEvent.setup();
      mockFetchHistory.mockImplementation(async ({ source }: { source: string }) =>
        historyPage(source === 'lichess' ? [IMPORTED_GAME] : [NEW, IMPORTED_GAME], {
          has_imported_games: true,
        }),
      );
      renderPage();
      await openSelector(user);
      await user.click(screen.getByRole('button', { name: 'Lichess' }));

      await waitFor(() => expect(openings()).toEqual(['Italian Game']));
      expect(mockFetchHistory).toHaveBeenLastCalledWith(
        expect.objectContaining({ source: 'lichess' }),
      );
      expect(screen.getByTestId('analysis-board')).toHaveAttribute('data-session-id', 'new');
      expect(mockFetchAnalysis).toHaveBeenCalledTimes(1);
    });

    it('shows the list of the last filter chosen when an older answer arrives after it', async () => {
      const user = userEvent.setup();
      const lichess = deferred();
      mockFetchHistory.mockImplementation(({ source }: { source: string }) =>
        source === 'lichess'
          ? lichess.promise
          : Promise.resolve(
              historyPage(source === 'all' ? [NEW, IMPORTED_GAME] : [NEW], {
                has_imported_games: true,
              }),
            ),
      );
      renderPage();
      await openSelector(user);
      await user.click(screen.getByRole('button', { name: 'Lichess' }));
      await user.click(screen.getByRole('button', { name: 'Ghost Replay' }));
      await waitFor(() => expect(openings()).toEqual(['Ruy Lopez']));

      await act(async () => lichess.resolve(historyPage([IMPORTED_GAME])));
      expect(openings()).toEqual(['Ruy Lopez']);
    });

    it('keeps the board when a filter change fails, and can retry', async () => {
      const user = userEvent.setup();
      mockFetchHistory.mockResolvedValueOnce(
        historyPage([NEW, IMPORTED_GAME], { has_imported_games: true }),
      );
      mockFetchHistory.mockRejectedValueOnce(new Error('Network error'));
      renderPage();
      await openSelector(user);
      await user.click(screen.getByRole('button', { name: 'Lichess' }));

      const retry = await screen.findByRole('button', { name: 'Retry' });
      expect(screen.getByTestId('analysis-board')).toHaveAttribute('data-session-id', 'new');
      expect(document.querySelector('.history-shell__error')).toBeNull();

      mockFetchHistory.mockResolvedValue(
        historyPage([IMPORTED_GAME], { has_imported_games: true }),
      );
      await user.click(retry);
      await waitFor(() => expect(openings()).toEqual(['Italian Game']));
      expect(mockFetchHistory).toHaveBeenLastCalledWith(
        expect.objectContaining({ source: 'lichess' }),
      );
    });

    it('loads older games into the open list and opens one', async () => {
      const user = userEvent.setup();
      mockFetchHistory.mockImplementation(async ({ cursor }: { cursor?: string }) =>
        cursor === 'c1' ? historyPage([OLD]) : historyPage([NEW], { next_cursor: 'c1' }),
      );
      renderPage();
      await openSelector(user);
      await user.click(screen.getByRole('button', { name: 'Load older games' }));

      await waitFor(() => expect(openings()).toEqual(['Ruy Lopez', 'French Defense']));
      expect(screen.queryByRole('button', { name: 'Load older games' })).toBeNull();
      await user.click(screen.getByText('French Defense'));
      await waitFor(() => expect(mockFetchAnalysis).toHaveBeenLastCalledWith('old'));
    });

    it('keeps the loaded games when older ones fail to load, and can retry', async () => {
      const user = userEvent.setup();
      mockFetchHistory.mockResolvedValueOnce(historyPage([NEW], { next_cursor: 'c1' }));
      mockFetchHistory.mockRejectedValueOnce(new Error('Network error'));
      mockFetchHistory.mockResolvedValueOnce(historyPage([OLD]));
      renderPage();
      await openSelector(user);
      await user.click(screen.getByRole('button', { name: 'Load older games' }));
      const retry = await screen.findByRole('button', { name: 'Retry' });
      expect(openings()).toEqual(['Ruy Lopez']);
      expect(screen.getByTestId('analysis-board')).toBeInTheDocument();

      await user.click(retry);
      await waitFor(() => expect(openings()).toEqual(['Ruy Lopez', 'French Defense']));
    });

    it('drops older games that arrive after the filter has changed', async () => {
      const user = userEvent.setup();
      const older = deferred();
      mockFetchHistory.mockImplementation(
        ({ source, cursor }: { source: string; cursor?: string }) =>
          cursor
            ? older.promise
            : Promise.resolve(
                historyPage(source === 'lichess' ? [IMPORTED_GAME] : [NEW], {
                  next_cursor: source === 'lichess' ? null : 'c1',
                  has_imported_games: true,
                }),
              ),
      );
      renderPage();
      await openSelector(user);
      await user.click(screen.getByRole('button', { name: 'Load older games' }));
      await user.click(screen.getByRole('button', { name: 'Lichess' }));
      await waitFor(() => expect(openings()).toEqual(['Italian Game']));

      await act(async () => older.resolve(historyPage([OLD])));
      expect(openings()).toEqual(['Italian Game']);
    });

    it('links an imported game to its Lichess page', async () => {
      mockFetchHistory.mockResolvedValue(
        historyPage([IMPORTED_GAME], { has_imported_games: true }),
      );
      renderPage();
      expect(
        await screen.findByRole('link', { name: 'View this game on Lichess' }),
      ).toHaveAttribute('href', IMPORTED_GAME.external_url);
    });

    it('names the opponent of an imported game on the board and in the stats', async () => {
      mockFetchHistory.mockResolvedValue(
        historyPage([IMPORTED_GAME], { has_imported_games: true }),
      );
      mockFetchAnalysis.mockResolvedValue({
        ...ANALYSIS_RESPONSE,
        session_id: IMPORTED_GAME.session_id,
        opponent_name: 'some_opponent',
      });
      renderPage();
      expect(await screen.findByTestId('analysis-board')).toHaveAttribute(
        'data-opponent-name',
        'some_opponent',
      );
      expect(
        screen.getByRole('button', { name: /all of some_opponent's/i }),
      ).toBeInTheDocument();
    });
  });

  it('shows empty state when no games played', async () => {
    mockFetchHistory.mockResolvedValue(historyPage([]));

    render(
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText('No games played yet')).toBeInTheDocument();
    });
  });

  describe('Lichess import', () => {
    const NEW = playedGame('new', 'Ruy Lopez');
    const ui = () => (
      <MemoryRouter>
        <HistoryPage />
      </MemoryRouter>
    );
    /** Answers the upload that is on its way. */
    let answerUpload: () => void;
    /** Answers the removal that is on its way. */
    let answerRemoval: (answer?: Response) => void;

    beforeEach(() => {
      signInAs(1);
      mockFetchHistory.mockResolvedValue(historyPage([NEW]));
      mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);
      vi.stubGlobal(
        'fetch',
        vi.fn<typeof fetch>(async (input, init) => {
          const url = String(input);
          if (url.includes('lichess.org/api/user/')) return json({ username: 'Player_1' });
          if (url.includes('lichess.org/api/games/')) {
            return new Response(ndjson(lichessGames(1)));
          }
          if (init?.method === 'DELETE') {
            return new Promise<Response>((resolve) => {
              answerRemoval = (
                answer = json({
                  removed_games: 1,
                  removed_targets: 0,
                  kept_targets: 0,
                  rating: { rating: 1240, is_provisional: false, games_played: 9 },
                }),
              ) => resolve(answer);
            });
          }
          if (init?.method !== 'POST') {
            return json({
              last_username: 'Player_1',
              external_ids: [],
              accounts: [{ username: 'Player_1', games: 1 }],
            });
          }
          return new Promise<Response>((resolve) => {
            answerUpload = () => resolve(json(allImported(JSON.parse(String(init.body)))));
          });
        }),
      );
    });

    afterEach(() => {
      vi.unstubAllGlobals();
      localStorage.removeItem(AUTH_STORAGE_KEYS.token);
    });

    const startImport = async (user: ReturnType<typeof userEvent.setup>) => {
      answerUpload = () => {};
      await user.click(await screen.findByRole('button', { name: 'Import from Lichess' }));
      await waitFor(() =>
        expect(screen.getByLabelText('Lichess username')).toHaveValue('Player_1'),
      );
      const requests = vi.mocked(fetch).mock.calls;
      await user.click(screen.getByRole('button', { name: 'Continue' }));
      await screen.findByRole('button', { name: 'Stop' });
      await waitFor(() =>
        expect(requests.filter(([, init]) => init?.method === 'POST')).toHaveLength(1),
      );
    };
    const finishImport = async () => {
      await act(async () => answerUpload());
      await screen.findByRole('button', { name: 'Done' });
    };

    it('shows all games afterwards, keeps the selected one and rereads its scores', async () => {
      const user = userEvent.setup();
      render(ui());
      await screen.findByTestId('analysis-board');
      await user.click(screen.getByRole('button', { name: /^Win vs/ }));
      expect(screen.queryByRole('group', { name: 'Show games from' })).toBeNull();
      await user.keyboard('{Escape}');

      await startImport(user);
      const lineageReads = mockFetchSessionOpenings.mock.calls.length;
      mockFetchHistory.mockClear();
      mockFetchHistory.mockResolvedValue(
        historyPage([IMPORTED_GAME, NEW], { has_imported_games: true }),
      );
      await finishImport();
      await user.click(screen.getByRole('button', { name: 'Done' }));

      expect(mockFetchHistory).toHaveBeenCalledTimes(1);
      expect(mockFetchHistory).toHaveBeenCalledWith(
        expect.objectContaining({ source: 'all' }),
      );
      expect(screen.getByTestId('analysis-board')).toHaveAttribute('data-session-id', 'new');
      expect(mockFetchSessionOpenings).toHaveBeenCalledTimes(lineageReads + 1);
      await user.click(screen.getByRole('button', { name: /^Win vs/ }));
      expect(screen.getByRole('group', { name: 'Show games from' })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'All' })).toHaveAttribute(
        'aria-pressed',
        'true',
      );
    });

    it('opens the newest game when the player had none', async () => {
      const user = userEvent.setup();
      mockFetchHistory.mockResolvedValue(historyPage([]));
      render(ui());
      await startImport(user);
      mockFetchHistory.mockResolvedValue(
        historyPage([IMPORTED_GAME], { has_imported_games: true }),
      );
      await finishImport();
      expect(await screen.findByTestId('analysis-board')).toHaveAttribute(
        'data-session-id',
        'imp-1',
      );
    });

    it('does not poll updating scores while it runs', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
        mockFetchSessionOpenings.mockResolvedValue({
          player_color: 'white',
          lineage: [],
          start_ply: 1,
          score_status: 'ready',
          scores_updating: true,
        });
        render(ui());
        await screen.findByTestId('analysis-board');
        await startImport(user);
        const reads = mockFetchSessionOpenings.mock.calls.length;
        await act(() => vi.advanceTimersByTimeAsync(10_000));
        expect(mockFetchSessionOpenings).toHaveBeenCalledTimes(reads);

        await finishImport();
        await act(() => vi.advanceTimersByTimeAsync(10_000));
        expect(mockFetchSessionOpenings.mock.calls.length).toBeGreaterThan(reads + 1);
      } finally {
        vi.useRealTimers();
      }
    });

    it('reads the games when a stopping import is closed, and again when it ends', async () => {
      const user = userEvent.setup();
      render(ui());
      await screen.findByTestId('analysis-board');
      await startImport(user);
      const lineageReads = mockFetchSessionOpenings.mock.calls.length;
      mockFetchHistory.mockClear();

      await user.click(screen.getByRole('button', { name: 'Stop' }));
      expect(mockFetchHistory).not.toHaveBeenCalled();
      await user.click(screen.getByRole('button', { name: 'Close' }));
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(mockFetchHistory).toHaveBeenCalledTimes(1);

      await act(async () => answerUpload());
      await waitFor(() => expect(mockFetchHistory).toHaveBeenCalledTimes(2));
      await waitFor(() =>
        expect(mockFetchSessionOpenings).toHaveBeenCalledTimes(lineageReads + 2),
      );
    });

    it('closes when the account changes, and says that the import stopped', async () => {
      const user = userEvent.setup();
      const { rerender } = render(ui());
      await startImport(user);

      signInAs(2);
      auth.current = {
        user: { id: 2, username: 'user_2', isAnonymous: true },
        isLoading: false,
      };
      rerender(ui());
      expect(screen.queryByRole('dialog')).toBeNull();
      await screen.findByTestId('analysis-board');
      mockFetchHistory.mockClear();
      await act(async () => answerUpload());

      expect(
        await screen.findByText(/stopped because the signed-in account changed/),
      ).toBeInTheDocument();
      expect(mockFetchHistory).not.toHaveBeenCalled();
      await user.click(screen.getByRole('button', { name: 'Dismiss' }));
      expect(screen.queryByText(/signed-in account changed/)).toBeNull();
    });

    const startRemoval = async (user: ReturnType<typeof userEvent.setup>) => {
      answerRemoval = () => {};
      mockFetchHistory.mockResolvedValue(
        historyPage([IMPORTED_GAME, NEW], { has_imported_games: true }),
      );
      const view = render(ui());
      expect(await screen.findByTestId('analysis-board')).toHaveAttribute(
        'data-session-id',
        'imp-1',
      );
      await user.click(screen.getByRole('button', { name: 'Import from Lichess' }));
      await user.click(await screen.findByRole('button', { name: 'Remove imported games' }));
      await user.click(screen.getByRole('button', { name: 'Remove 1 game' }));
      const requests = vi.mocked(fetch).mock.calls;
      await waitFor(() =>
        expect(requests.filter(([, init]) => init?.method === 'DELETE')).toHaveLength(1),
      );
      return view;
    };

    it('drops the removed games and says what was removed', async () => {
      const user = userEvent.setup();
      await startRemoval(user);
      mockFetchHistory.mockResolvedValue(historyPage([NEW]));
      await act(async () => answerRemoval());

      const notice = await screen.findByText(/^Removed 1 game\. Your Elo is 1240\./);
      expect(notice.closest('[role="status"]')).toHaveFocus();
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(await screen.findByTestId('analysis-board')).toHaveAttribute(
        'data-session-id',
        'new',
      );
      await user.click(screen.getByRole('button', { name: 'Dismiss' }));
      expect(screen.queryByText(/^Removed 1 game/)).toBeNull();
    });

    it('starts no import until a removal is answered, also with the dialog closed', async () => {
      const user = userEvent.setup();
      await startRemoval(user);
      await user.keyboard('{Escape}');
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(screen.getByText(/You can import again when this is done/)).toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: 'Import from Lichess' }));
      expect(screen.queryByRole('dialog')).toBeNull();

      await act(async () => answerRemoval());
      await screen.findByText(/^Removed 1 game/);
      await startImport(user);
      await finishImport();
      expect(screen.queryByText(/^Removed 1 game/)).toBeNull();
    });

    it('says that a removal failed after the dialog was closed', async () => {
      vi.spyOn(console, 'error').mockImplementation(() => {});
      const user = userEvent.setup();
      await startRemoval(user);
      await user.keyboard('{Escape}');
      mockFetchHistory.mockClear();
      await act(async () => answerRemoval(json({ detail: 'no' }, 500)));

      expect(
        await screen.findByText(/confirm that the games were removed\. Try again/),
      ).toBeInTheDocument();
      expect(mockFetchHistory).not.toHaveBeenCalled();
      await user.click(screen.getByRole('button', { name: 'Import from Lichess' }));
      expect(
        await screen.findByRole('button', { name: 'Remove imported games' }),
      ).toBeInTheDocument();
    });

    it('does not tell another account about a removal', async () => {
      const user = userEvent.setup();
      const { rerender } = await startRemoval(user);
      signInAs(2);
      auth.current = {
        user: { id: 2, username: 'user_2', isAnonymous: true },
        isLoading: false,
      };
      rerender(ui());
      await screen.findByTestId('analysis-board');
      mockFetchHistory.mockClear();
      await act(async () => answerRemoval());
      expect(screen.queryByText(/^Removed/)).toBeNull();
      expect(mockFetchHistory).not.toHaveBeenCalled();
    });

    it('is offered in the selector popup on narrow screens', async () => {
      setMatchMedia(true);
      const user = userEvent.setup();
      render(ui());
      await screen.findByTestId('analysis-board');
      expect(screen.queryByRole('button', { name: 'Import from Lichess' })).toBeNull();
      const trigger = screen.getByRole('button', { name: /^Win vs/ });
      await user.click(trigger);
      await user.click(screen.getByRole('button', { name: 'Import from Lichess' }));
      expect(screen.getByRole('dialog')).toBeInTheDocument();
      expect(screen.queryByRole('listbox')).toBeNull();
      await user.click(screen.getByRole('button', { name: 'Cancel' }));
      expect(trigger).toHaveFocus();
    });
  });

  // The no-analysis fallback panel is the only place the /api/history
  // average_centipawn_loss field is rendered — and the surface where an unanalyzed
  // game used to read as "0", i.e. perfect play.
  //
  // It is reached by a TERMINAL analysis failure (g-22t8.3): a transient rejection now
  // keeps the pane in its loading state while the retries run, so the fallback can no
  // longer flicker in mid-poll as though it were the final answer.
  describe('no-analysis summary panel', () => {
    it('renders an em-dash for Avg CPL when no player move was evaluated', async () => {
      mockFetchHistory.mockResolvedValue(historyPage(UNANALYZED_HISTORY_RESPONSE));
      mockFetchAnalysis.mockRejectedValue(new ApiError('no analysis', { status: 404 }));

      render(
        <MemoryRouter>
          <HistoryPage />
        </MemoryRouter>
      );

      await waitFor(() => {
        expect(screen.getByText('Avg CPL')).toBeInTheDocument();
      });
      expect(summaryStat('Avg CPL')).toHaveTextContent('—');
      expect(summaryStat('Avg CPL')).not.toHaveTextContent('0');
    });

    it('renders a genuine Avg CPL of 0 as "0" — perfect play, not missing data', async () => {
      mockFetchHistory.mockResolvedValue(historyPage([
        {
          ...UNANALYZED_HISTORY_RESPONSE[0],
          summary: {
            ...UNANALYZED_HISTORY_RESPONSE[0].summary,
            total_moves: 24,
            average_centipawn_loss: 0,
          },
        },
      ]));
      mockFetchAnalysis.mockRejectedValue(new ApiError('no analysis', { status: 404 }));

      render(
        <MemoryRouter>
          <HistoryPage />
        </MemoryRouter>
      );

      await waitFor(() => {
        expect(screen.getByText('Avg CPL')).toBeInTheDocument();
      });
      // A truthiness fallback (|| '—') would wrongly render an em-dash here.
      expect(summaryStat('Avg CPL')).toHaveTextContent('0');
    });
  });

  // g-22t8.2: the stats pane must read the SAME exact-best-projected moves the board
  // renders (and that GameAnalysisPage already feeds its own pane), or a promoted move
  // shows its gold "best" star while the pane beside it still counts it an inaccuracy.
  describe('exact-best projection before stats', () => {
    /** Player is white: a 40-CPL inaccuracy that IS the position best, plus a 20-CPL good. */
    const PROJECTION_ANALYSIS = (positionTrusted: boolean) => ({
      ...ANALYSIS_RESPONSE,
      moves: [
        {
          move_san: 'e4',
          move_uci: 'e2e4',
          fen_before: STARTING_FEN,
          fen_after: 'rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq e3 0 1',
          color: 'white',
          classification: 'inaccuracy',
          eval_delta: 40,
        },
        {
          move_san: 'e5',
          move_uci: 'e7e5',
          fen_after: 'rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2',
          color: 'black',
          classification: 'good',
          eval_delta: 10,
        },
        {
          move_san: 'Nf3',
          move_uci: 'g1f3',
          fen_after: 'rnbqkbnr/pppp1ppp/8/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R b KQkq - 1 2',
          color: 'white',
          classification: 'good',
          eval_delta: 20,
        },
      ],
      position_analysis: {
        [STARTING_FEN]: {
          best_move_uci: 'e2e4',
          best_move_san: 'e4',
          best_move_eval_cp: 30,
          best_move_eval_mate: null,
          best_line_uci: ['e2e4', 'e7e5'],
          position_trusted: positionTrusted,
        },
      },
    });

    /** Player Avg CPL is the first of the two Avg CPL cells (player, then opponent). */
    const playerAvgCpl = (): Element =>
      document.querySelectorAll('.history-stats-pane__value--acpl')[0];

    /** The `moves` prop the board actually received, read back off the mock's rows. */
    const boardMoves = (): { classification: string | null; delta: string | null }[] =>
      screen.getAllByTestId('board-move').map((el) => ({
        classification: el.getAttribute('data-classification'),
        delta: el.getAttribute('data-delta'),
      }));

    it('promotes a played move equal to the TRUSTED position best before computing stats', async () => {
      mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
      mockFetchAnalysis.mockResolvedValue(PROJECTION_ANALYSIS(true));

      render(
        <MemoryRouter>
          <HistoryPage />
        </MemoryRouter>
      );

      await screen.findByTestId('analysis-board');

      // Promotion sets eval_delta to 0, NOT null — the move stays in the Avg CPL
      // denominator with a 0 numerator: (0 + 20) / 2 = 10, not 20.
      expect(screen.getByLabelText('Your Inaccuracies: 0')).toBeInTheDocument();
      expect(playerAvgCpl()).toHaveTextContent('10');

      // The board gets the same projected array, not raw analysis.moves: e4 promoted,
      // the other two untouched.
      expect(boardMoves()).toEqual([
        { classification: 'best', delta: '0' },
        { classification: 'good', delta: '10' },
        { classification: 'good', delta: '20' },
      ]);
    });

    it('leaves the move alone when the position is UNTRUSTED — and the stats say so', async () => {
      mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
      mockFetchAnalysis.mockResolvedValue(PROJECTION_ANALYSIS(false));

      render(
        <MemoryRouter>
          <HistoryPage />
        </MemoryRouter>
      );

      await screen.findByTestId('analysis-board');

      // Assert the VALUES, not merely "no promotion": the trust gate holding only
      // proves the untrusted best didn't drive the result, not that what we fell back
      // to is right. (40 + 20) / 2 = 30.
      expect(screen.getByLabelText('Your Inaccuracies: 1')).toBeInTheDocument();
      expect(playerAvgCpl()).toHaveTextContent('30');

      expect(boardMoves()).toEqual([
        { classification: 'inaccuracy', delta: '40' },
        { classification: 'good', delta: '10' },
        { classification: 'good', delta: '20' },
      ]);
    });
  });

  // g-22t8.3: the four poll outcomes must stay distinct — still-processing (active),
  // incomplete (terminal), stale (terminal, board survives) and analysis load failure
  // (which is NOT the page-level history error and must not blank the page).
  describe('poll outcomes', () => {
    const POLL_INTERVAL_MS = 2000;
    const POLL_MAX_ATTEMPTS = 60;

    /** An analysis the backend has not finished evaluating: no accuracy yet. */
    const INCOMPLETE = {
      ...ANALYSIS_RESPONSE,
      is_complete: false,
      summary: { ...ANALYSIS_RESPONSE.summary, accuracy: null },
    };

    const TWO_GAMES = [
      HISTORY_RESPONSE[0],
      {
        ...HISTORY_RESPONSE[0],
        session_id: 'def-456',
        result: 'resign',
        opening_name: 'French Defense',
      },
    ];

    beforeEach(() => {
      vi.useFakeTimers();
    });

    afterEach(() => {
      vi.useRealTimers();
    });

    /** Flush the pending fetches' microtasks without advancing the poll clock. */
    const settle = () =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });

    /** Advance past every scheduled poll. The async variant flushes the microtasks
     *  between polls, so each poll's own timer is picked up in the same call. */
    const exhaustPolls = () =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * (POLL_MAX_ATTEMPTS + 1));
      });

    /** The accuracy cell — the only stat that renders the pending state. */
    const accuracyCell = () => document.querySelector('.history-stats-pane__value--you');

    /** Pick the second game from the dropdown. fireEvent, not userEvent: userEvent's
     *  internal delay does not cooperate with the fake clock these tests depend on, and
     *  the selector's trigger and options are plain onClick handlers. */
    const selectSecondGame = async () => {
      fireEvent.click(screen.getByRole('button', { name: /Win vs 1500/ }));
      fireEvent.click(screen.getAllByRole('option')[1]);
      await settle();
    };

    const renderPage = () =>
      render(
        <MemoryRouter>
          <HistoryPage />
        </MemoryRouter>,
      );

    it('keeps the active processing notice while polls are still running', async () => {
      mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
      mockFetchAnalysis.mockResolvedValue(INCOMPLETE);

      renderPage();
      await settle();

      expect(screen.getByTestId('analysis-board')).toBeInTheDocument();
      expect(screen.getByText(/Analysis still processing/)).toBeInTheDocument();
      expect(accuracyCell()).toHaveTextContent('computing');
      // Neither terminal notice may render while polling continues.
      expect(screen.queryByText(/Analysis incomplete/)).not.toBeInTheDocument();
      expect(screen.queryByText(/showing the last loaded result/)).not.toBeInTheDocument();
    });

    it('keeps polling a complete move grid until its missing evaluation is repaired', async () => {
      const unresolved = {
        ...ANALYSIS_RESPONSE,
        expected_total_moves: 3,
        analyzed_moves: 3,
        is_complete: true,
        moves: ANALYSIS_RESPONSE.moves.map((move, index) => ({
          ...move,
          eval_cp: index === 2 ? null : 10,
          eval_mate: null,
        })),
        summary: { ...ANALYSIS_RESPONSE.summary, accuracy: null },
      };
      const repaired = {
        ...unresolved,
        moves: unresolved.moves.map((move, index) =>
          index === 2 ? { ...move, eval_cp: 15 } : move,
        ),
        summary: { ...unresolved.summary, accuracy: 87 },
      };
      mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
      mockFetchAnalysis
        .mockResolvedValueOnce(unresolved)
        .mockResolvedValueOnce(repaired);

      renderPage();
      await settle();

      expect(screen.getByText(/Analysis still processing/)).toBeInTheDocument();
      expect(accuracyCell()).toHaveTextContent('computing');

      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
      });

      expect(accuracyCell()).toHaveTextContent('87%');
      expect(screen.queryByText(/Analysis still processing/)).not.toBeInTheDocument();
      expect(mockFetchAnalysis).toHaveBeenCalledTimes(2);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 2);
      });
      expect(mockFetchAnalysis).toHaveBeenCalledTimes(2);
    });

    describe('list refresh after waiting for an analysis', () => {
      const row = (id: string, opening: string) => playedGame(id, opening);
      const openings = () =>
        screen
          .getAllByRole('option')
          .map((option) => option.querySelector('.custom-dropdown__opening')?.textContent);

      /** Load two pages, then let the poll finish with `fresh` as the newest page. */
      const refreshWith = async (fresh: unknown[]) => {
        mockFetchAnalysis
          .mockResolvedValueOnce(INCOMPLETE)
          .mockResolvedValue(ANALYSIS_RESPONSE);
        mockFetchHistory
          .mockResolvedValueOnce(historyPage([row('g3', 'Old name')], { next_cursor: 'c1' }))
          .mockResolvedValueOnce(historyPage([row('g2', 'French')], { next_cursor: 'c2' }))
          .mockResolvedValueOnce(historyPage(fresh, { next_cursor: 'fresh' }));
        renderPage();
        await settle();
        fireEvent.click(screen.getByRole('button', { name: /Win vs 1500/ }));
        fireEvent.click(screen.getByRole('button', { name: 'Load older games' }));
        await settle();
        await act(async () => {
          await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
        });
        expect(mockFetchHistory).toHaveBeenCalledTimes(3);
      };

      it('updates and adds rows, and keeps the loaded pages, the cursor and the selection', async () => {
        await refreshWith([row('g4', 'Caro-Kann'), row('g3', 'New name')]);

        expect(openings()).toEqual(['Caro-Kann', 'New name', 'French']);
        expect(screen.getByRole('button', { name: /Win vs 1500/ })).toHaveTextContent('New name');
        expect(screen.getByTestId('analysis-board')).toHaveAttribute('data-session-id', 'g3');

        mockFetchHistory.mockResolvedValueOnce(historyPage([row('g1', 'Dutch')]));
        fireEvent.click(screen.getByRole('button', { name: 'Load older games' }));
        await settle();
        expect(mockFetchHistory).toHaveBeenLastCalledWith(
          expect.objectContaining({ cursor: 'c2' }),
        );
        expect(openings()).toEqual(['Caro-Kann', 'New name', 'French', 'Dutch']);
      });

      it('drops a page that shares no game with the list', async () => {
        await refreshWith([row('g9', 'Caro-Kann'), row('g8', 'Dutch')]);
        expect(openings()).toEqual(['Old name', 'French']);
      });

      it('does not run when the first answer was complete', async () => {
        mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
        mockFetchAnalysis.mockResolvedValue(ANALYSIS_RESPONSE);
        renderPage();
        await settle();
        expect(screen.getByTestId('analysis-board')).toBeInTheDocument();
        expect(mockFetchHistory).toHaveBeenCalledTimes(1);
      });
    });

    it('stays in the loading state through the retry window, claiming nothing about a payload it never got', async () => {
      mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
      mockFetchAnalysis.mockRejectedValue(new Error('Network error'));

      renderPage();
      await settle();

      expect(screen.getByText('Loading analysis...')).toBeInTheDocument();
      // "still processing" describes the PAYLOAD; there is no payload.
      expect(screen.queryByText(/Analysis still processing/)).not.toBeInTheDocument();
      expect(screen.queryByText(/Failed to load analysis/)).not.toBeInTheDocument();
      // ...and the history-row summary is not the final answer yet either.
      expect(screen.queryByText('Avg CPL')).not.toBeInTheDocument();

      expect(mockFetchAnalysis).toHaveBeenCalledTimes(1);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
      });
      expect(mockFetchAnalysis).toHaveBeenCalledTimes(2);
    });

    it('renders the board when a retry succeeds after a failed initial fetch', async () => {
      // Guards the unconditional setAnalysisLoading(false): the retry is not the initial
      // attempt, so an isInitial-guarded clear would leave the pane on "Loading
      // analysis..." forever with a good payload in hand.
      mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
      mockFetchAnalysis
        .mockRejectedValueOnce(new Error('Network error'))
        .mockResolvedValue(ANALYSIS_RESPONSE);

      renderPage();
      await settle();
      expect(screen.getByText('Loading analysis...')).toBeInTheDocument();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
      });

      expect(screen.queryByText('Loading analysis...')).not.toBeInTheDocument();
      expect(screen.getByTestId('analysis-board')).toBeInTheDocument();
      expect(screen.queryByText(/Failed to load analysis/)).not.toBeInTheDocument();
      expect(screen.queryByText(/Analysis incomplete/)).not.toBeInTheDocument();
    });

    it('goes terminal-incomplete when the payload never completes', async () => {
      mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
      mockFetchAnalysis.mockResolvedValue(INCOMPLETE);

      renderPage();
      await settle();
      await exhaustPolls();

      expect(screen.getByTestId('analysis-board')).toBeInTheDocument();
      expect(screen.queryByText(/Analysis still processing/)).not.toBeInTheDocument();
      expect(screen.getByText(/Analysis incomplete/)).toBeInTheDocument();
      // Accuracy stops pretending it is coming.
      expect(accuracyCell()).toHaveTextContent('—');
      expect(accuracyCell()).not.toHaveTextContent('computing');

      // Polling has stopped.
      const calls = mockFetchAnalysis.mock.calls.length;
      await exhaustPolls();
      expect(mockFetchAnalysis).toHaveBeenCalledTimes(calls);
    });

    it('keeps the board and goes stale when refresh polls fail transiently to exhaustion', async () => {
      mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
      mockFetchAnalysis
        .mockResolvedValueOnce(INCOMPLETE)
        .mockRejectedValue(new Error('Network error'));

      renderPage();
      await settle();
      await exhaustPolls();

      expect(screen.getByTestId('analysis-board')).toBeInTheDocument();
      expect(screen.getByText(/showing the last loaded result/)).toBeInTheDocument();
      expect(screen.queryByText(/Failed to load analysis/)).not.toBeInTheDocument();
      expect(screen.queryByText(/Analysis still processing/)).not.toBeInTheDocument();
    });

    it('keeps the board and goes stale when a refresh poll fails permanently', async () => {
      mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
      mockFetchAnalysis
        .mockResolvedValueOnce(INCOMPLETE)
        .mockRejectedValue(new ApiError('Game session not found', { status: 404 }));

      renderPage();
      await settle();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
      });

      // Terminal at the first failing refresh — no need to spend the 60 attempts.
      expect(screen.getByTestId('analysis-board')).toBeInTheDocument();
      expect(screen.getByText(/showing the last loaded result/)).toBeInTheDocument();
      expect(screen.queryByText('Game session not found')).not.toBeInTheDocument();

      const calls = mockFetchAnalysis.mock.calls.length;
      await exhaustPolls();
      expect(mockFetchAnalysis).toHaveBeenCalledTimes(calls);
    });

    it('surfaces an analysis load failure when no payload ever arrives', async () => {
      mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
      mockFetchAnalysis.mockRejectedValue(new Error('Network error'));

      renderPage();
      await settle();
      await exhaustPolls();

      expect(screen.getByText('Failed to load analysis')).toBeInTheDocument();
      expect(screen.queryByTestId('analysis-board')).not.toBeInTheDocument();
      expect(screen.queryByText(/showing the last loaded result/)).not.toBeInTheDocument();
    });

    it('stops polling immediately on a permanent error on the initial fetch', async () => {
      mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
      mockFetchAnalysis.mockRejectedValue(
        new ApiError('Game session not found', { status: 404 }),
      );

      renderPage();
      await settle();

      expect(screen.getByText('Game session not found')).toBeInTheDocument();
      expect(screen.queryByTestId('analysis-board')).not.toBeInTheDocument();

      await exhaustPolls();
      expect(mockFetchAnalysis).toHaveBeenCalledTimes(1);
    });

    it('clears a terminal notice when a different game is selected', async () => {
      mockFetchHistory.mockResolvedValue(historyPage(TWO_GAMES));
      mockFetchAnalysis.mockImplementation((id: string) =>
        id === 'def-456' ? Promise.resolve(ANALYSIS_RESPONSE) : Promise.resolve(INCOMPLETE),
      );

      renderPage();
      await settle();
      await exhaustPolls();
      expect(screen.getByText(/Analysis incomplete/)).toBeInTheDocument();

      await selectSecondGame();

      expect(screen.queryByText(/Analysis incomplete/)).not.toBeInTheDocument();
      expect(screen.getByTestId('analysis-board')).toBeInTheDocument();
      expect(screen.queryByText(/Failed to load analysis/)).not.toBeInTheDocument();
    });

    // B2: the analysis error is NOT the history-list error. Writing it into the page-level
    // `error` hides the whole selected-game area — including, on a phone, the only game
    // selector — and selecting another game does not clear it. That is a dead end.
    describe('analysis failure does not blank the page', () => {
      it('keeps the list, the selector and the summary fallback, and reports in-pane', async () => {
        mockFetchHistory.mockResolvedValue(historyPage(HISTORY_RESPONSE));
        mockFetchAnalysis.mockRejectedValue(
          new ApiError('Game session not found', { status: 404 }),
        );

        renderPage();
        await settle();

        expect(screen.getByRole('button', { name: /Win vs 1500/ })).toBeInTheDocument();
        expect(screen.getByText('Avg CPL')).toBeInTheDocument();
        expect(document.querySelector('.history-shell__error')).toBeNull();

        const inPane = document.querySelector('.analysis-pane__error');
        expect(inPane).toHaveTextContent('Game session not found');
      });

      it('recovers when another game is selected', async () => {
        mockFetchHistory.mockResolvedValue(historyPage(TWO_GAMES));
        mockFetchAnalysis.mockImplementation((id: string) =>
          id === 'def-456'
            ? Promise.resolve(ANALYSIS_RESPONSE)
            : Promise.reject(new ApiError('Game session not found', { status: 404 })),
        );

        renderPage();
        await settle();
        expect(screen.getByText('Game session not found')).toBeInTheDocument();

        await selectSecondGame();

        expect(screen.queryByText('Game session not found')).not.toBeInTheDocument();
        expect(screen.getByTestId('analysis-board')).toBeInTheDocument();
      });

      it('leaves a working selector in the pane on narrow screens, where the board carries it', async () => {
        setMatchMedia(true);
        mockFetchHistory.mockResolvedValue(historyPage(TWO_GAMES));
        mockFetchAnalysis.mockImplementation((id: string) =>
          id === 'def-456'
            ? Promise.resolve(ANALYSIS_RESPONSE)
            : Promise.reject(new ApiError('Game session not found', { status: 404 })),
        );

        renderPage();
        await settle();

        // No board, so no mobileToolbar — the pane has to supply the selector itself.
        expect(screen.queryByTestId('analysis-board')).not.toBeInTheDocument();
        expect(
          document.querySelector('.analysis-pane__shell > .game-selector-row'),
        ).toBeInTheDocument();
        expect(screen.getAllByRole('button', { name: /Win vs 1500/ })).toHaveLength(1);

        await selectSecondGame();

        expect(screen.queryByText('Game session not found')).not.toBeInTheDocument();
        expect(screen.getByTestId('analysis-board')).toBeInTheDocument();
      });
    });
  });
});
