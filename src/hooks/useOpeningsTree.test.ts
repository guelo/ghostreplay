import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { useOpeningsTree } from "./useOpeningsTree";
import type {
  OpeningPlayerColor,
  TreeColumn,
  TreeNode,
  TreeResponse,
} from "../utils/api";

/**
 * Focused tests for the user-selected (third type) cache scope (g-obh5). A
 * user-selected node is line-scoped — the backend only emits it as the selected
 * move of its column — so the hook's prefix no-fetch path must NOT reuse a deeper
 * response that carries one when rendering a shorter prefix, or the selected
 * sibling would leak as a navigable child of a position that no longer selects
 * it. The broader state machine is covered by OpeningsPage.test.tsx.
 */

const getOpeningTreeMock = vi.fn();
const getOpeningTreeStatusMock = vi.fn();

vi.mock("../utils/api", () => ({
  getOpeningTree: (...args: unknown[]) => getOpeningTreeMock(...args),
  getOpeningTreeStatus: (...args: unknown[]) => getOpeningTreeStatusMock(...args),
}));

function tn(overrides: Partial<TreeNode> & { uci: string }): TreeNode {
  return {
    parent_fen: "parent",
    child_fen: "child",
    san: overrides.uci,
    ply: 1,
    opening_name: null,
    eco: null,
    in_book: true,
    is_navigable: true,
    is_observed: false,
    is_user_selected: false,
    is_prepared: false,
    user_choice_count: 0,
    encounter_count: 0,
    opening_score: null,
    confidence: null,
    coverage: null,
    sample_size: null,
    game_count: null,
    last_practiced_at: null,
    eval_cp: null,
    eval_mate: null,
    terminal_reason: null,
    drill_opening_key: null,
    is_selected: false,
    ...overrides,
  };
}

function tc(
  ply: number,
  nodes: TreeNode[],
  selectedUci: string | null = null,
): TreeColumn {
  return { position_fen: `pos-${ply}`, ply, selected_uci: selectedUci, nodes };
}

function tr(overrides: Partial<TreeResponse> = {}): TreeResponse {
  return {
    player_color: "white",
    canonical_line: [],
    selected_fen: "sel",
    selected_ply: 0,
    selected_is_terminal: false,
    selected_terminal_reason: null,
    drill_opening_key: null,
    root_eval_cp: null,
    root_eval_mate: null,
    root_opening_score: null,
    root_coverage: null,
    root_game_count: null,
    root_confidence: null,
    columns: [],
    batch_computed_at: null,
    model_version: "v2",
    ...overrides,
  };
}

const baseRoute = { playerColor: "white" as const, opening: null };

describe("useOpeningsTree — user-selected cache scope (g-obh5)", () => {
  beforeEach(() => {
    getOpeningTreeMock.mockReset();
    // Default: cache is warm, so the fetch path is unchanged for these tests.
    getOpeningTreeStatusMock.mockReset();
    getOpeningTreeStatusMock.mockResolvedValue({
      player_color: "white",
      state: "warm",
    });
  });

  it("refetches the exact prefix when the displayed response carries a user-selected node", async () => {
    // Deep response a2a3,a7a6: a7a6 is a user-selected (third type) child of the
    // a2a3 position (and a2a3 itself is user-selected at the root column).
    getOpeningTreeMock.mockResolvedValue(
      tr({
        canonical_line: ["a2a3", "a7a6"],
        columns: [
          tc(
            0,
            [tn({ uci: "a2a3", san: "a3", ply: 1, is_user_selected: true, in_book: false })],
            "a2a3",
          ),
          tc(
            1,
            [tn({ uci: "a7a6", san: "a6", ply: 2, is_user_selected: true, in_book: false })],
            "a7a6",
          ),
        ],
      }),
    );

    const { result, rerender } = renderHook(
      (props: { playerColor: "white"; opening: null; moves: string[] }) =>
        useOpeningsTree(props),
      { initialProps: { ...baseRoute, moves: ["a2a3", "a7a6"] } },
    );
    await waitFor(() => expect(result.current.isSettled).toBe(true));
    expect(getOpeningTreeMock).toHaveBeenCalledTimes(1);

    // Back to the a2a3 prefix: the displayed deep response carries a user-selected
    // node, so the no-fetch prefix path must bail → an exact ["a2a3"] refetch.
    getOpeningTreeMock.mockResolvedValue(
      tr({
        canonical_line: ["a2a3"],
        columns: [
          tc(
            0,
            [tn({ uci: "a2a3", san: "a3", ply: 1, is_user_selected: true, in_book: false })],
            "a2a3",
          ),
        ],
      }),
    );
    rerender({ ...baseRoute, moves: ["a2a3"] });

    await waitFor(() => expect(getOpeningTreeMock).toHaveBeenCalledTimes(2));
    expect(getOpeningTreeMock).toHaveBeenLastCalledWith(
      expect.objectContaining({ moves: ["a2a3"] }),
      expect.anything(),
    );
  });

  it("reuses the displayed response without refetching for a plain (book) prefix", async () => {
    // No user-selected node anywhere → the prefix no-fetch path stays in effect.
    getOpeningTreeMock.mockResolvedValue(
      tr({
        canonical_line: ["e2e4", "e7e5"],
        columns: [
          tc(0, [tn({ uci: "e2e4", san: "e4", ply: 1 })], "e2e4"),
          tc(1, [tn({ uci: "e7e5", san: "e5", ply: 2 })], "e7e5"),
        ],
      }),
    );

    const { result, rerender } = renderHook(
      (props: { playerColor: "white"; opening: null; moves: string[] }) =>
        useOpeningsTree(props),
      { initialProps: { ...baseRoute, moves: ["e2e4", "e7e5"] } },
    );
    await waitFor(() => expect(result.current.isSettled).toBe(true));
    expect(getOpeningTreeMock).toHaveBeenCalledTimes(1);

    // Back to the e2e4 prefix: a superset response with no third-type node is
    // reused with no network.
    rerender({ ...baseRoute, moves: ["e2e4"] });
    await waitFor(() =>
      expect(result.current.canonicalLine).toEqual(["e2e4"]),
    );
    expect(getOpeningTreeMock).toHaveBeenCalledTimes(1);
  });
});

describe("useOpeningsTree — cold-cache bootstrap gate (g-k4z2)", () => {
  // Poll cadence mirrors STATUS_POLL_INTERVAL_MS in useOpeningsTree.ts.
  const POLL_MS = 2000;

  beforeEach(() => {
    getOpeningTreeMock.mockReset();
    getOpeningTreeStatusMock.mockReset();
  });

  it("shows the initializing state while building, then loads the tree once warm", async () => {
    vi.useFakeTimers();
    try {
      // First probe is still building (the one-time bootstrap), second is warm.
      getOpeningTreeStatusMock
        .mockResolvedValueOnce({ player_color: "white", state: "building" })
        .mockResolvedValueOnce({ player_color: "white", state: "warm" });
      getOpeningTreeMock.mockResolvedValue(tr({ canonical_line: [] }));

      const { result } = renderHook(() =>
        useOpeningsTree({ ...baseRoute, moves: [] }),
      );

      // First /tree/status probe resolves "building" → explicit initializing
      // state, and crucially NO /tree fetch is issued (no silent server block).
      await act(async () => {
        await Promise.resolve();
      });
      expect(result.current.pageStatus).toBe("initializing");
      expect(getOpeningTreeMock).not.toHaveBeenCalled();

      // After one poll interval the next probe is warm → the tree loads.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_MS);
      });
      expect(getOpeningTreeMock).toHaveBeenCalledTimes(1);
      expect(result.current.pageStatus).toBe("ready");
    } finally {
      vi.useRealTimers();
    }
  });

  it("probes status at most once per color (warm stays warm for the session)", async () => {
    getOpeningTreeStatusMock.mockResolvedValue({
      player_color: "white",
      state: "warm",
    });
    getOpeningTreeMock.mockResolvedValue(
      tr({
        canonical_line: ["e2e4"],
        columns: [tc(0, [tn({ uci: "e2e4", san: "e4", ply: 1 })], "e2e4")],
      }),
    );

    const { result, rerender } = renderHook(
      (props: { playerColor: "white"; opening: null; moves: string[] }) =>
        useOpeningsTree(props),
      { initialProps: { ...baseRoute, moves: [] as string[] } },
    );
    await waitFor(() => expect(result.current.isSettled).toBe(true));
    expect(getOpeningTreeStatusMock).toHaveBeenCalledTimes(1);

    // A divergent line for the same (now known-warm) color forces a fresh fetch
    // but skips the status probe — warm is remembered per color.
    rerender({ ...baseRoute, moves: ["d2d4"] });
    await waitFor(() => expect(getOpeningTreeMock).toHaveBeenCalledTimes(2));
    expect(getOpeningTreeStatusMock).toHaveBeenCalledTimes(1);
  });

  it("surfaces a retry-able PAGE error (not a pinned setup screen) when the poll times out after a tree was shown", async () => {
    vi.useFakeTimers();
    try {
      // White loads warm (so a previous tree is displayed + displayedRef is set).
      getOpeningTreeStatusMock.mockResolvedValue({
        player_color: "white",
        state: "warm",
      });
      getOpeningTreeMock.mockResolvedValue(tr({ canonical_line: [] }));

      const { result, rerender } = renderHook(
        (props: {
          playerColor: "white" | "black";
          opening: null;
          moves: string[];
        }) => useOpeningsTree(props),
        {
          initialProps: {
            playerColor: "white" as "white" | "black",
            opening: null,
            moves: [] as string[],
          },
        },
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(result.current.isSettled).toBe(true);

      // Switch to a cold color whose one-time bootstrap never finishes.
      getOpeningTreeStatusMock.mockReset();
      getOpeningTreeStatusMock.mockResolvedValue({
        player_color: "black",
        state: "building",
      });
      rerender({ playerColor: "black", opening: null, moves: [] });
      await act(async () => {
        await Promise.resolve();
      });
      expect(result.current.pageStatus).toBe("initializing");

      // Exhaust the 60×2s poll cap. Despite a previous (white) tree still in
      // displayedRef, this must become a retry-able PAGE error — not an append
      // error that would leave the setup screen pinned with no Retry.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(130_000);
      });
      expect(result.current.pageStatus).toBe("error");
      expect(result.current.view).toBeNull();
      expect(result.current.error).toMatch(/still being set up/i);
    } finally {
      vi.useRealTimers();
    }
  });

  it("treats a /tree bootstrap_timeout as a retry-able setup state, not ready", async () => {
    // Warm status gate passes, but the /tree fetch races onto a degraded,
    // still-building book-only tree (the batch was pruned/invalidated): it must
    // NOT render as ready.
    getOpeningTreeStatusMock.mockResolvedValue({
      player_color: "white",
      state: "warm",
    });
    getOpeningTreeMock.mockResolvedValue(
      tr({ canonical_line: [], cache_state: "bootstrap_timeout" }),
    );

    const { result } = renderHook(() =>
      useOpeningsTree({ ...baseRoute, moves: [] }),
    );
    await waitFor(() => expect(result.current.pageStatus).toBe("error"));
    expect(result.current.isSettled).toBe(false);
    expect(result.current.error).toMatch(/finishing setup/i);
  });
});

describe("useOpeningsTree — following a score rebuild (g-score-freshness)", () => {
  type Props = { playerColor: OpeningPlayerColor; opening: null; moves: string[] };
  type Params = { playerColor: OpeningPlayerColor; moves: string[] };

  const OLD = "2026-12-01T00:00:00Z";
  const NEW = "2026-12-02T00:00:00Z";
  // The server: its latest batch, whether that misses games, and its cache state.
  let server: { batch: string | null; updating: boolean; state: string };

  const treeFor = ({ playerColor, moves }: Params) =>
    tr({
      player_color: playerColor,
      canonical_line: moves,
      columns: [
        ...moves.map((uci, ply) => tc(ply, [tn({ uci, ply: ply + 1 })], uci)),
        tc(moves.length, []),
      ],
      batch_computed_at: server.batch,
      scores_updating: server.updating,
    });
  const advance = (ms: number) =>
    act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  const returnToTab = () =>
    act(async () => {
      window.dispatchEvent(new Event("focus"));
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(0);
    });
  const route = (moves: string[], playerColor: OpeningPlayerColor = "white") => ({
    playerColor,
    moves,
    opening: null,
  });
  const mount = async (moves: string[] = []) => {
    const hook = renderHook((props: Props) => useOpeningsTree(props), {
      initialProps: route(moves),
    });
    await advance(0);
    expect(hook.result.current.isSettled).toBe(true);
    getOpeningTreeMock.mockClear();
    getOpeningTreeStatusMock.mockClear();
    return hook;
  };

  beforeEach(() => {
    vi.useFakeTimers();
    server = { batch: OLD, updating: false, state: "warm" };
    getOpeningTreeMock.mockReset();
    getOpeningTreeMock.mockImplementation(async (p: Params) => treeFor(p));
    getOpeningTreeStatusMock.mockReset();
    getOpeningTreeStatusMock.mockImplementation(async (color: string) => ({
      player_color: color,
      state: server.state,
      scores_updating: server.updating,
      batch_computed_at: server.batch,
    }));
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("keeps the old tree while updating and replaces it once, then goes quiet", async () => {
    server.updating = true;
    const { result } = await mount(["e2e4"]);
    expect(result.current.scoresUpdating).toBe(true);

    await advance(6000);
    expect(getOpeningTreeStatusMock).toHaveBeenCalledTimes(2);
    expect(getOpeningTreeMock).not.toHaveBeenCalled();
    expect(result.current.batchComputedAt).toBe(OLD);

    server = { batch: NEW, updating: false, state: "warm" };
    await advance(3000);
    expect(result.current.batchComputedAt).toBe(NEW);
    expect(result.current.scoresUpdating).toBe(false);
    expect(result.current.canonicalLine).toEqual(["e2e4"]);

    await advance(60_000);
    expect(getOpeningTreeStatusMock).toHaveBeenCalledTimes(3);
    expect(getOpeningTreeMock).toHaveBeenCalledTimes(1);
  });

  it("never serves an updating response from the cache", async () => {
    server.updating = true;
    const { rerender } = await mount(["e2e4"]);
    rerender(route(["d2d4"]));
    await advance(0);
    rerender(route(["e2e4"]));
    await advance(0);
    expect(getOpeningTreeMock).toHaveBeenCalledTimes(2);
  });

  it("keeps polling after a step back along the line", async () => {
    server.updating = true;
    const { result, rerender } = await mount(["e2e4", "e7e5"]);
    rerender(route(["e2e4"]));
    await advance(3000);
    expect(getOpeningTreeMock).not.toHaveBeenCalled();
    expect(result.current.scoresUpdating).toBe(true);

    server = { batch: NEW, updating: false, state: "warm" };
    await advance(3000);
    expect(result.current.batchComputedAt).toBe(NEW);
    expect(result.current.canonicalLine).toEqual(["e2e4"]);
  });

  it("repeats the background request when the route changes during it", async () => {
    server.updating = true;
    const { result, rerender } = await mount(["e2e4", "e7e5"]);
    server = { batch: NEW, updating: false, state: "warm" };
    let finishFirst!: () => void;
    getOpeningTreeMock.mockImplementationOnce(
      (p: Params) =>
        new Promise((resolve) => {
          finishFirst = () => resolve(treeFor(p));
        }),
    );
    await advance(3000);
    rerender(route(["e2e4"]));
    await act(async () => finishFirst());

    expect(getOpeningTreeMock).toHaveBeenLastCalledWith(
      expect.objectContaining({ moves: ["e2e4"] }),
      expect.anything(),
    );
    expect(result.current.batchComputedAt).toBe(NEW);
    expect(result.current.canonicalLine).toEqual(["e2e4"]);
  });

  it("stops after 40 attempts, still says so, and resumes on a tab return", async () => {
    server.updating = true;
    const { result } = await mount();
    await advance(200_000);
    expect(getOpeningTreeStatusMock).toHaveBeenCalledTimes(40);
    expect(result.current.scoresUpdating).toBe(true);

    await returnToTab();
    await advance(3000);
    expect(getOpeningTreeStatusMock).toHaveBeenCalledTimes(42);
  });

  it("stops polling on unmount", async () => {
    server.updating = true;
    const { unmount } = await mount();
    unmount();
    await advance(60_000);
    expect(getOpeningTreeStatusMock).not.toHaveBeenCalled();
  });

  it("asks only for the status on a tab return when nothing changed", async () => {
    await mount();
    await returnToTab();
    await advance(60_000);
    expect(getOpeningTreeStatusMock).toHaveBeenCalledTimes(1);
    expect(getOpeningTreeMock).not.toHaveBeenCalled();
  });

  it("ignores a failed status request on a tab return", async () => {
    const { result } = await mount();
    getOpeningTreeStatusMock.mockRejectedValueOnce(new Error("offline"));
    await returnToTab();
    await advance(60_000);
    expect(getOpeningTreeStatusMock).toHaveBeenCalledTimes(1);
    expect(result.current.pageStatus).toBe("ready");

    server.batch = NEW;
    await returnToTab();
    expect(result.current.batchComputedAt).toBe(NEW);
  });

  it("replaces a plain opening book after a first import elsewhere", async () => {
    server.batch = null;
    const { result } = await mount();
    server.state = "building";
    await returnToTab();
    expect(result.current.pageStatus).toBe("ready");
    expect(result.current.scoresUpdating).toBe(true);

    server = { batch: NEW, updating: false, state: "warm" };
    await advance(3000);
    expect(result.current.batchComputedAt).toBe(NEW);
    expect(result.current.scoresUpdating).toBe(false);
  });

  it("names the scores on screen, and checks for newer ones on request", async () => {
    const { result, rerender } = await mount();
    const shown = result.current.scoreSnapshot;
    expect(shown?.batchComputedAt).toBe(result.current.batchComputedAt);

    server.batch = NEW;
    act(() => result.current.checkScores());
    await advance(0);
    expect(result.current.scoreSnapshot?.batchComputedAt).toBe(NEW);

    // The old color's tree stays on screen until the other color's arrives.
    getOpeningTreeMock.mockReturnValueOnce(new Promise(() => {}));
    rerender(route([], "black"));
    await advance(0);
    expect(result.current.scoreSnapshot).toBeNull();
  });

  it("fetches the other color again after a tab return", async () => {
    const { rerender } = await mount();
    rerender(route([], "black"));
    await advance(0);
    await returnToTab();
    getOpeningTreeMock.mockClear();
    rerender(route([]));
    await advance(0);
    expect(getOpeningTreeMock).toHaveBeenCalledTimes(1);
  });

  it("drops cached lines of an older batch when a newer one arrives", async () => {
    const { result, rerender } = await mount(["e2e4"]);
    rerender(route(["d2d4"]));
    await advance(0);
    server.batch = NEW;
    rerender(route(["c2c4"]));
    await advance(0);
    getOpeningTreeMock.mockClear();

    rerender(route(["e2e4"]));
    await advance(0);
    expect(getOpeningTreeMock).toHaveBeenCalledTimes(1);
    expect(result.current.batchComputedAt).toBe(NEW);
    // The lines of the new batch stay cached.
    rerender(route(["c2c4"]));
    await advance(0);
    expect(getOpeningTreeMock).toHaveBeenCalledTimes(1);
  });

  /** Answers the next tree request as of now, but only when `deliver` is called. */
  const holdNextTree = () => {
    let deliver!: () => void;
    getOpeningTreeMock.mockImplementationOnce((p: Params) => {
      const response = treeFor(p);
      return new Promise((resolve) => {
        deliver = () => resolve(response);
      });
    });
    return () => act(async () => deliver());
  };

  it.each([
    ["the scores are updating", { batch: OLD, updating: true, state: "warm" }],
    ["a newer batch is there", { batch: NEW, updating: false, state: "warm" }],
  ])("does not trust a tree requested before a check said that %s", async (_, news) => {
    const { result, rerender } = await mount(["e2e4"]);
    const deliverOldTree = holdNextTree();
    rerender(route(["d2d4"]));
    server = news;
    await returnToTab();
    expect(result.current.scoresUpdating).toBe(true);

    await deliverOldTree();
    expect(result.current.canonicalLine).toEqual(["d2d4"]);
    expect(result.current.batchComputedAt).toBe(OLD);
    expect(result.current.scoresUpdating).toBe(true);

    server = { batch: NEW, updating: false, state: "warm" };
    await advance(3000);
    expect(result.current.batchComputedAt).toBe(NEW);
    expect(result.current.scoresUpdating).toBe(false);
    expect(result.current.canonicalLine).toEqual(["d2d4"]);
  });

  it("accepts a tree of the batch that a check called current during its request", async () => {
    const { result, rerender } = await mount(["e2e4"]);
    server.batch = NEW;
    const deliverNewTree = holdNextTree();
    rerender(route(["d2d4"]));
    await returnToTab();
    await deliverNewTree();
    expect(result.current.batchComputedAt).toBe(NEW);
    expect(result.current.scoresUpdating).toBe(false);

    await advance(60_000);
    expect(getOpeningTreeMock).toHaveBeenCalledTimes(1);
    expect(getOpeningTreeStatusMock).toHaveBeenCalledTimes(1);
  });

  /** Answers the next status request as of now, but only when `deliver` is called. */
  const holdNextStatus = () => {
    let deliver!: () => void;
    getOpeningTreeStatusMock.mockImplementationOnce((color: string) => {
      const status = {
        player_color: color,
        state: server.state,
        scores_updating: server.updating,
        batch_computed_at: server.batch,
      };
      return new Promise((resolve) => {
        deliver = () => resolve(status);
      });
    });
    return () => act(async () => deliver());
  };

  it("finishes a check when a tree requested before it arrives first", async () => {
    const { result, rerender } = await mount(["e2e4"]);
    const deliverOldTree = holdNextTree();
    rerender(route(["d2d4"]));
    server.updating = true;
    const deliverStatus = holdNextStatus();
    await returnToTab();
    await deliverOldTree();
    await deliverStatus();
    expect(result.current.canonicalLine).toEqual(["d2d4"]);
    expect(result.current.scoresUpdating).toBe(true);

    server = { batch: NEW, updating: false, state: "warm" };
    await advance(3000);
    expect(result.current.batchComputedAt).toBe(NEW);
    expect(result.current.scoresUpdating).toBe(false);
  });

  it("checks a first tree that was still loading at the tab return", async () => {
    const { result, rerender } = await mount();
    const deliverOldTree = holdNextTree();
    rerender(route([], "black"));
    await advance(0);
    server.batch = NEW;
    await returnToTab();
    await deliverOldTree();
    await advance(0);
    expect(result.current.batchComputedAt).toBe(NEW);
    expect(result.current.scoresUpdating).toBe(false);
  });

  it.each(["after", "before"])(
    "asks again for a color left during its check, back %s the other tree arrived",
    async (when) => {
      const { result, rerender } = await mount(["e2e4"]);
      server.batch = NEW;
      holdNextStatus();
      await returnToTab();
      if (when === "before") holdNextTree();
      rerender(route([], "black"));
      await advance(0);
      rerender(route(["e2e4"]));
      await advance(3000);
      expect(result.current.canonicalLine).toEqual(["e2e4"]);
      expect(result.current.batchComputedAt).toBe(NEW);
      expect(result.current.scoresUpdating).toBe(false);
    },
  );

  it.each(["fails", "gives an older answer"])(
    "keeps polling when an updating tree arrives during a check that %s",
    async (outcome) => {
      const { result, rerender } = await mount(["e2e4"]);
      let finishCheck!: () => void;
      getOpeningTreeStatusMock.mockImplementationOnce(
        (color: string) =>
          new Promise((resolve, reject) => {
            finishCheck = () =>
              outcome === "fails"
                ? reject(new Error("offline"))
                : resolve({
                    player_color: color,
                    state: "warm",
                    scores_updating: false,
                    batch_computed_at: OLD,
                  });
          }),
      );
      await returnToTab();
      server.updating = true;
      rerender(route(["d2d4"]));
      await advance(0);
      expect(result.current.scoresUpdating).toBe(true);
      await act(async () => finishCheck());
      expect(result.current.scoresUpdating).toBe(true);

      server = { batch: NEW, updating: false, state: "warm" };
      await advance(3000);
      expect(result.current.batchComputedAt).toBe(NEW);
      expect(result.current.scoresUpdating).toBe(false);
    },
  );

  it("says that the scores are old while loading newer ones fails", async () => {
    const { result } = await mount();
    server.batch = NEW;
    getOpeningTreeMock.mockRejectedValueOnce(new Error("offline"));
    await returnToTab();
    expect(result.current.batchComputedAt).toBe(OLD);
    expect(result.current.scoresUpdating).toBe(true);

    await advance(3000);
    expect(result.current.batchComputedAt).toBe(NEW);
    expect(result.current.scoresUpdating).toBe(false);
  });

  it("keeps the tree when a new line of its color hits an unfinished setup", async () => {
    const { result, rerender } = await mount(["e2e4"]);
    getOpeningTreeMock.mockImplementationOnce(async (p: Params) => ({
      ...treeFor(p),
      cache_state: "bootstrap_timeout",
    }));
    rerender(route(["d2d4"]));
    await advance(0);
    expect(result.current.appendStatus).toBe("error");
    expect(result.current.view).not.toBeNull();

    // Retry waits for the setup behind the tree, not on the setup screen.
    server.state = "building";
    act(() => result.current.retry());
    await advance(0);
    expect(result.current.pageStatus).toBe("ready");
    server = { batch: NEW, updating: false, state: "warm" };
    await advance(2000);
    expect(result.current.canonicalLine).toEqual(["d2d4"]);
  });
});
