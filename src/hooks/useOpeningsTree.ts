import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  getOpeningTree,
  getOpeningTreeStatus,
  type OpeningPlayerColor,
  type OpeningScoreSnapshot,
  type TreeResponse,
} from "../utils/api";
import { buildTreeView, type TreeView } from "../openings/treeView";
import { useTabReturn } from "./useTabReturn";

/**
 * Narrow data-flow hook for the `/openings` tree page. Owns the request
 * lifecycle, a local response cache, the stale-request guard, and the
 * page-vs-append status split. Chess instances and DOM effects stay OUTSIDE any
 * store — there is deliberately no Zustand here.
 *
 * See g-tree-page-state's design for the full state machine. The two keys are
 * deliberately different: `requestKey` (lookup, drives whether we fetch) gives a
 * legacy `opening=<fen>` link a distinct key from root so it can never
 * short-circuit the backend FEN→line resolution, while `canonicalKey` (store)
 * lets backtracking to a prefix of a canonical line hit the cache.
 */

export type PageStatus = "loading" | "initializing" | "ready" | "error";
export type AppendStatus = "idle" | "loading" | "error";

/** Cold-cache poll cadence + ceiling: 2 minutes before surfacing a retry-able
 *  error (g-k4z2). A first import waits here for the replay of all its games. */
const STATUS_POLL_INTERVAL_MS = 2000;
const STATUS_POLL_MAX_ATTEMPTS = 60;

/** Following a rebuild with a tree on screen: 2 minutes. The interval is longer than
 *  the scheduler's 1.5 s quiet window, so polling never postpones the rebuild. */
const FOLLOW_INTERVAL_MS = 3000;
const FOLLOW_MAX_ATTEMPTS = 40;

export interface OpeningsTreeRoute {
  playerColor: OpeningPlayerColor;
  moves: string[];
  opening: string | null;
}

export interface UseOpeningsTreeResult {
  view: TreeView | null;
  pageStatus: PageStatus;
  appendStatus: AppendStatus;
  error: string | null;
  /** Canonical line for the CURRENT route, only while settled; else null. */
  canonicalLine: string[] | null;
  /** The rendered view is settled and canonical for the current route. */
  isSettled: boolean;
  /** Batch snapshot time of the displayed response; null => book-only. */
  batchComputedAt: string | null;
  /** The displayed scores still miss the player's latest games. */
  scoresUpdating: boolean;
  /** The published scores on screen. Null without any, and while the tree on screen
   *  is still the other color's. */
  scoreSnapshot: OpeningScoreSnapshot | null;
  /** Ask whether newer scores exist and, if so, follow them until they are shown. */
  checkScores: () => void;
  retry: () => void;
}

/** Everything needed to build the view + describe the current request status. */
interface RenderState {
  /** The route this render state was computed for. `isSettled`/`canonicalLine`
   *  are only trusted while this matches the current route — see below. */
  routeKey: string;
  response: TreeResponse | null;
  selectionLine: string[];
  loadedThroughPly: number;
  isExactResponseLine: boolean;
  pageStatus: PageStatus;
  appendStatus: AppendStatus;
  error: string | null;
  canonicalLine: string[] | null;
  isSettled: boolean;
}

interface Displayed {
  response: TreeResponse;
  /** The full canonical line the response represents (its superset extent). */
  line: string[];
  /** The server said that these scores miss committed games, or the check that would
   *  tell was cut off. */
  outdated: boolean;
}

/** The server's last word that a tree on screen misses games. A tree requested before
 *  it says nothing about the time after it, so each request remembers the notice it
 *  started from, and a new object marks a new notice. */
interface OutdatedNotice {
  /** The batch that was current by then; absent while the scores were updating. */
  currentBatch?: string | null;
}

/** The route as the async work needs it: what to request and where to store it. */
interface RouteTarget extends OpeningsTreeRoute {
  requestKey: string;
  routeKey: string;
  /** The user returned to the tab while this was loading: its tree can be older. */
  checkWhenShown: boolean;
}

function makeRequestKey(
  color: OpeningPlayerColor,
  moves: string[],
  opening: string | null,
): string {
  const linePart = moves.length
    ? `m:${moves.join(" ")}`
    : `o:${opening ?? ""}`;
  return `${color}\n${linePart}`;
}

function makeCanonicalKey(
  color: OpeningPlayerColor,
  canonicalLine: string[],
): string {
  return `${color}\nm:${canonicalLine.join(" ")}`;
}

/** Identity of a route: a settled render for routeKey A must not be read as the
 *  canonical answer for route B (the render state lags the URL by one frame). */
function makeRouteKey(
  color: OpeningPlayerColor,
  movesKey: string,
  opening: string | null,
): string {
  return `${color}\n${movesKey}\n${opening ?? ""}`;
}

/** Whether a response carries any user-selected (third type) node, memoized per
 *  response object. Such a node is line-scoped — the backend only emits it as the
 *  selected move of its column — so a deeper response must not be reused (via the
 *  prefix no-fetch path) for a shorter prefix, or the selected sibling would leak
 *  as a navigable child of a position that no longer selects it (g-obh5). */
const selectedNodeCache = new WeakMap<TreeResponse, boolean>();
function responseHasSelectedNode(response: TreeResponse): boolean {
  const cached = selectedNodeCache.get(response);
  if (cached !== undefined) {
    return cached;
  }
  const has = response.columns.some((column) =>
    column.nodes.some((node) => node.is_user_selected),
  );
  selectedNodeCache.set(response, has);
  return has;
}

/** Length of the shared leading prefix of two UCI lines. */
function commonPrefix(left: string[], right: string[]): number {
  let i = 0;
  while (i < left.length && i < right.length && left[i] === right[i]) {
    i += 1;
  }
  return i;
}

function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

/** Abortable sleep — rejects AbortError (silenced by isAbortError) when the
 *  route changes mid-wait, so a cold-cache poll can never outlive its effect. */
function delay(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(new DOMException("Aborted", "AbortError"));
      return;
    }
    const onAbort = () => {
      clearTimeout(timer);
      reject(new DOMException("Aborted", "AbortError"));
    };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

/** The explicit one-time "Setting up your opening tree…" render. `response` is
 *  null so the page shows the setup screen (not stale columns of another color)
 *  while the cold-cache bootstrap runs. */
function initializingRender(routeKey: string, line: string[]): RenderState {
  return {
    routeKey,
    response: null,
    selectionLine: line,
    loadedThroughPly: 0,
    isExactResponseLine: false,
    pageStatus: "initializing",
    appendStatus: "idle",
    error: null,
    canonicalLine: null,
    isSettled: false,
  };
}

function settledRender(
  routeKey: string,
  response: TreeResponse,
  line: string[],
  isExactResponseLine: boolean,
): RenderState {
  return {
    routeKey,
    response,
    selectionLine: line,
    loadedThroughPly: line.length,
    isExactResponseLine,
    pageStatus: "ready",
    appendStatus: "idle",
    error: null,
    canonicalLine: line,
    isSettled: true,
  };
}

export function useOpeningsTree(
  route: OpeningsTreeRoute,
): UseOpeningsTreeResult {
  const { playerColor, moves, opening } = route;
  const movesKey = JSON.stringify(moves);

  const cacheRef = useRef<Map<string, TreeResponse>>(new Map());
  const displayedRef = useRef<Displayed | null>(null);
  const versionRef = useRef(0);
  // Colors whose cache we've confirmed warm this session. Warm stays warm until a
  // deploy/page reload (a new game only triggers a background revalidate, not a
  // registry change), so the status probe runs at most once per color and warm
  // reads are otherwise unchanged (g-k4z2).
  const warmColorsRef = useRef<Set<OpeningPlayerColor>>(new Set());
  const [retryNonce, setRetryNonce] = useState(0);

  // --- Following a score rebuild -------------------------------------------
  const targetRef = useRef<RouteTarget | null>(null);
  // The route effect has a request running; its response will replace the tree.
  const routeRequestPendingRef = useRef(false);
  // The poll for the color on screen. Kept after its attempts ran out, so that only a
  // tab return, another color or a current tree makes room for a new one.
  const followRef = useRef<{
    color: OpeningPlayerColor;
    controller: AbortController;
    /** A status request is running. */
    checking: boolean;
  } | null>(null);
  const noticeRef = useRef<OutdatedNotice>({});
  // The response known to miss games, for rendering.
  const [outdatedResponse, setOutdatedResponse] = useState<TreeResponse | null>(
    null,
  );

  const currentRouteKey = makeRouteKey(playerColor, movesKey, opening);

  const [render, setRender] = useState<RenderState>(() => ({
    routeKey: currentRouteKey,
    response: null,
    selectionLine: moves,
    loadedThroughPly: 0,
    isExactResponseLine: false,
    pageStatus: "loading",
    appendStatus: "idle",
    error: null,
    canonicalLine: null,
    isSettled: false,
  }));

  const retry = useCallback(() => {
    setRetryNonce((value) => value + 1);
  }, []);

  const dropCached = useCallback(
    (isStale: (response: TreeResponse) => boolean) => {
      for (const [key, response] of cacheRef.current) {
        if (isStale(response)) cacheRef.current.delete(key);
      }
    },
    [],
  );

  const stopFollowing = useCallback(() => {
    followRef.current?.controller.abort();
    followRef.current = null;
  }, []);

  /** Keep the tree on screen, but remember that its scores miss games. The cached
   *  lines of its color come from the same batch or an older one. */
  const markOutdated = useCallback(
    (displayed: Displayed) => {
      displayed.outdated = true;
      setOutdatedResponse(displayed.response);
      dropCached((r) => r.player_color === displayed.response.player_color);
    },
    [dropCached],
  );

  /** Put a response on screen as the settled answer for `target`. `notice` is the one
   *  that its request started from. */
  const showResponse = useCallback(
    (target: RouteTarget, response: TreeResponse, notice: OutdatedNotice) => {
      // canonical_line as the selection line renders a backend truncation of a
      // stale/invalid input line as the canonical line.
      const line = response.canonical_line;
      const displayed = { response, line, outdated: false };
      displayedRef.current = displayed;
      setRender(settledRender(target.routeKey, response, line, true));
      if (response.scores_updating) noticeRef.current = {};
      const isCurrent =
        !response.scores_updating &&
        (notice === noticeRef.current ||
          response.batch_computed_at === noticeRef.current.currentBatch);
      if (!isCurrent) {
        markOutdated(displayed);
        return;
      }
      // The answer to a running check can be newer than this tree, so let it finish.
      if (!followRef.current?.checking) stopFollowing();
      // One batch per color, or stepping between lines would mix scores from before
      // and after a rebuild.
      dropCached(
        (r) =>
          r.player_color === response.player_color &&
          r.batch_computed_at !== response.batch_computed_at,
      );
      cacheRef.current.set(
        makeCanonicalKey(target.playerColor, line),
        response,
      );
      cacheRef.current.set(target.requestKey, response);
    },
    [dropCached, markOutdated, stopFollowing],
  );

  /** Fetch the current line again and swap the tree on screen. Not through the route
   *  effect: its prefix rule would answer from the tree that is being replaced. */
  const refreshDisplayed = useCallback(
    async (color: OpeningPlayerColor, signal: AbortSignal) => {
      for (;;) {
        const target = targetRef.current;
        if (target?.playerColor !== color || routeRequestPendingRef.current) {
          return;
        }
        const version = versionRef.current;
        const notice = noticeRef.current;
        const response = await getOpeningTree(
          {
            playerColor: color,
            moves: target.moves,
            opening: target.opening,
          },
          { signal },
        );
        if (signal.aborted) return;
        if (versionRef.current !== version) continue; // again, for the new line
        if (response.cache_state !== "bootstrap_timeout") {
          showResponse(target, response, notice);
        }
        return;
      }
    },
    [showResponse],
  );

  /** Poll until a current tree of `color` is on screen; showing one ends the poll.
   *  A tab return checks at once, and ends it if the tree on screen is current. */
  const follow = useCallback(
    async (color: OpeningPlayerColor, checkNow: boolean) => {
      stopFollowing();
      const controller = new AbortController();
      const poll = { color, controller, checking: false };
      followRef.current = poll;
      const { signal } = controller;
      for (let attempt = 0; attempt < FOLLOW_MAX_ATTEMPTS; attempt += 1) {
        try {
          if (attempt > 0 || !checkNow) await delay(FOLLOW_INTERVAL_MS, signal);
          const notice = noticeRef.current;
          poll.checking = true;
          const status = await getOpeningTreeStatus(color, { signal }).finally(
            () => {
              poll.checking = false;
            },
          );
          const displayed = displayedRef.current;
          if (signal.aborted || !displayed) return;
          if (status.state !== "warm" || status.scores_updating) {
            noticeRef.current = {};
            markOutdated(displayed);
          } else if (
            // Otherwise a tree has said since that the scores are updating.
            notice === noticeRef.current &&
            (displayed.outdated ||
              status.batch_computed_at !== displayed.response.batch_computed_at)
          ) {
            noticeRef.current = { currentBatch: status.batch_computed_at };
            markOutdated(displayed);
            await refreshDisplayed(color, signal);
          }
        } catch {
          // A failed request costs an attempt; a failed check of a current tree waits
          // for the next tab return.
        }
        if (signal.aborted) return;
        // Read again each time: the route effect can replace the tree meanwhile.
        if (!displayedRef.current?.outdated) {
          stopFollowing();
          return;
        }
      }
    },
    [markOutdated, refreshDisplayed, stopFollowing],
  );

  useEffect(() => stopFollowing, [stopFollowing]);

  const checkScores = useCallback(() => {
    const color = displayedRef.current?.response.player_color;
    if (color && color === targetRef.current?.playerColor) {
      dropCached((r) => r.player_color !== color);
      void follow(color, true);
      return;
    }
    // No tree of the current color is on screen, so there is nothing to compare yet.
    if (targetRef.current) targetRef.current.checkWhenShown = true;
    // Forget the other color, so that going back to it asks the server.
    stopFollowing();
    cacheRef.current.clear();
    displayedRef.current = null;
  }, [dropCached, follow, stopFollowing]);

  useTabReturn(checkScores);

  useEffect(() => {
    // Bump the version on EVERY route change so any in-flight resolution from a
    // prior run is dropped by the guard even when this run does not fetch. The
    // AbortController additionally cancels the network for the common case.
    versionRef.current += 1;
    const version = versionRef.current;
    const requestKey = makeRequestKey(playerColor, moves, opening);
    const routeKey = makeRouteKey(playerColor, movesKey, opening);
    const target: RouteTarget = {
      playerColor,
      moves,
      opening,
      requestKey,
      routeKey,
      checkWhenShown: false,
    };
    targetRef.current = target;
    routeRequestPendingRef.current = false;
    if (followRef.current && followRef.current.color !== playerColor) {
      const left = displayedRef.current;
      if (followRef.current.checking && left) {
        // This check will not finish. Coming back to its color must ask again.
        left.outdated = true;
        dropCached((r) => r.player_color === left.response.player_color);
      }
      stopFollowing();
    }
    const followIfOutdated = () => {
      if (displayedRef.current?.outdated && !followRef.current) {
        void follow(playerColor, false);
      }
    };

    // Step 1 — exact cache hit: render settled, no network.
    const cached = cacheRef.current.get(requestKey);
    if (cached) {
      displayedRef.current = {
        response: cached,
        line: cached.canonical_line,
        outdated: false,
      };
      setRender(settledRender(routeKey, cached, cached.canonical_line, true));
      return;
    }

    const displayed = displayedRef.current;
    const requestedLine = moves;

    // Step 2 — prefix no-fetch path. All four guards are required:
    //   - opening == null: a legacy opening=<fen> (moves=[], a prefix of any
    //     line) must still fetch so the backend resolves the FEN→line.
    //   - same color: a color switch must re-hydrate color-specific metrics.
    //   - prefix: the displayed response is a superset of the requested line.
    //   - no user-selected node: a displayed response carrying a line-scoped
    //     third-type node must refetch the exact prefix, or the selected sibling
    //     would leak as a navigable child of a shorter prefix (g-obh5).
    if (
      opening == null &&
      displayed != null &&
      displayed.response.player_color === playerColor &&
      commonPrefix(displayed.line, requestedLine) === requestedLine.length &&
      !responseHasSelectedNode(displayed.response)
    ) {
      setRender({
        routeKey,
        response: displayed.response,
        selectionLine: requestedLine,
        loadedThroughPly: requestedLine.length,
        isExactResponseLine: false,
        pageStatus: "ready",
        appendStatus: "idle",
        error: null,
        // A prefix of a canonical line is itself canonical for THIS route —
        // expose the requested line, not the deeper displayed line, so the page
        // does not canonicalize the URL forward to the deeper line.
        canonicalLine: requestedLine,
        isSettled: true,
      });
      followIfOutdated();
      return;
    }

    // Step 3 — extend / sibling / divergent / color-switch: provisional view +
    // fetch. The provisional view renders displayed columns through the
    // divergence, expands the divergence node, and drops everything deeper; the
    // page draws the frontier placeholder.
    const controller = new AbortController();
    const isSuperseded = () =>
      controller.signal.aborted || versionRef.current !== version;
    // A tree of this color stays on screen whatever the cache state; the setup
    // screen is only for a color that has none.
    const keepsTree = () =>
      displayedRef.current?.response.player_color === playerColor;
    routeRequestPendingRef.current = true;
    if (displayed) {
      const divergence = commonPrefix(displayed.line, requestedLine);
      setRender({
        routeKey,
        response: displayed.response,
        selectionLine: requestedLine.slice(0, divergence + 1),
        loadedThroughPly: divergence,
        isExactResponseLine: false,
        pageStatus: "ready",
        appendStatus: "loading",
        error: null,
        canonicalLine: null,
        isSettled: false,
      });
    } else {
      setRender({
        routeKey,
        response: null,
        selectionLine: requestedLine,
        loadedThroughPly: 0,
        isExactResponseLine: false,
        pageStatus: "loading",
        appendStatus: "idle",
        error: null,
        canonicalLine: null,
        isSettled: false,
      });
    }

    // A retry-able full-page error for the cold-cache setup flow. Unlike onReject,
    // it never keeps stale columns: the setup screen is a full-screen takeover
    // (response is null), so a failure there must clear to a page error with a
    // Retry — not an inline append error gated on a (now wrong-color) displayed
    // response (g-k4z2).
    const setSetupError = (message: string) => {
      setRender({
        routeKey,
        response: null,
        selectionLine: requestedLine,
        loadedThroughPly: 0,
        isExactResponseLine: false,
        pageStatus: "error",
        appendStatus: "idle",
        error: message,
        canonicalLine: null,
        isSettled: false,
      });
    };

    const onSetupError = (error: unknown) => {
      if (isAbortError(error) || isSuperseded()) {
        return;
      }
      if (keepsTree()) {
        onReject(error);
        return;
      }
      setSetupError(
        error instanceof Error ? error.message : "Failed to load openings",
      );
    };

    const onResolve = (response: TreeResponse, notice: OutdatedNotice) => {
      if (isSuperseded()) {
        return;
      }
      routeRequestPendingRef.current = false;
      if (response.cache_state === "bootstrap_timeout") {
        // Raced past the status gate onto a degraded, still-building book-only
        // tree (the warm batch was pruned/invalidated between the status probe
        // and this fetch). Don't cache/render it as ready: drop the warm memo so
        // a retry re-runs the status poll, and surface a retry-able setup state.
        warmColorsRef.current.delete(playerColor);
        onSetupError(
          new Error(
            "Your opening tree is still finishing setup. Retry in a moment.",
          ),
        );
        return;
      }
      // Step 4 — resolve: render settled and, if current, store under both keys.
      showResponse(target, response, notice);
      if (target.checkWhenShown) {
        void follow(playerColor, true);
      } else {
        followIfOutdated();
      }
    };

    const onReject = (error: unknown) => {
      if (isAbortError(error) || isSuperseded()) {
        return;
      }
      // Step 5 — reject. No displayed columns → page error (full retry); else
      // the frontier placeholder becomes an inline error and the existing
      // columns are left untouched. A cold-cache poll timeout has no displayed
      // columns, so it surfaces as a retry-able page error.
      const message =
        error instanceof Error ? error.message : "Failed to load openings";
      if (!displayedRef.current) {
        setRender({
          routeKey,
          response: null,
          selectionLine: requestedLine,
          loadedThroughPly: 0,
          isExactResponseLine: false,
          pageStatus: "error",
          appendStatus: "idle",
          error: message,
          canonicalLine: null,
          isSettled: false,
        });
      } else {
        setRender((prev) => ({
          ...prev,
          appendStatus: "error",
          error: message,
        }));
      }
    };

    const runFetch = () => {
      const notice = noticeRef.current;
      return getOpeningTree(
        { playerColor, moves, opening },
        { signal: controller.signal },
      )
        .then((response) => onResolve(response, notice))
        .catch(onReject);
    };

    // Cold-cache gate (g-k4z2): the cold (user, color) bootstrap is a one-time
    // ~22s wait, so probe the cheap /tree/status first and, while it is building,
    // show an explicit "Setting up…" state and poll instead of firing /tree (which
    // would block server-side for the whole bootstrap behind a silent spinner).
    // Warm stays warm for the session, so we probe at most once per color.
    const ensureWarm = async (): Promise<boolean> => {
      for (let attempt = 0; attempt < STATUS_POLL_MAX_ATTEMPTS; attempt += 1) {
        const status = await getOpeningTreeStatus(playerColor, {
          signal: controller.signal,
        });
        if (versionRef.current !== version) {
          return false; // superseded by a newer route
        }
        if (status.state === "warm") {
          return true;
        }
        // building / cold: surface the one-time setup screen and wait a beat. The
        // first warm probe never renders this, so a warm color shows no flash.
        if (!keepsTree()) {
          setRender(initializingRender(routeKey, requestedLine));
        }
        await delay(STATUS_POLL_INTERVAL_MS, controller.signal);
        if (versionRef.current !== version) {
          return false;
        }
      }
      throw new Error(
        "Your opening tree is still being set up. Retry in a moment.",
      );
    };

    const request = warmColorsRef.current.has(playerColor)
      ? runFetch()
      : ensureWarm()
        .then((warm) => {
          if (versionRef.current !== version || !warm) {
            return;
          }
          warmColorsRef.current.add(playerColor);
          return runFetch();
        })
        // A status-poll failure / timeout is a setup-flow failure (full-screen
        // takeover), so it surfaces as a retry-able page error — never the
        // append-error path, which would otherwise pin a permanent setup screen
        // with no Retry once a previous tree had been displayed (g-k4z2).
        .catch(onSetupError);
    void request.finally(() => {
      if (!isSuperseded()) routeRequestPendingRef.current = false;
    });

    return () => {
      controller.abort();
    };
    // `moves` is captured by content via movesKey; reading displayed/cache from
    // refs keeps them out of the deps so the effect runs only on route change.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [playerColor, movesKey, opening, retryNonce]);

  const view = useMemo(() => {
    if (!render.response) {
      return null;
    }
    return buildTreeView(render.response, {
      selectionLine: render.selectionLine,
      loadedThroughPly: render.loadedThroughPly,
      isExactResponseLine: render.isExactResponseLine,
    });
  }, [render]);

  // The render state lags the URL by one frame on a route change (the effect
  // runs after render). Only trust the settled/canonical fields when they were
  // computed for the CURRENT route, so the page never canonicalizes the URL
  // using a previous route's line.
  const isCurrent = render.routeKey === currentRouteKey;

  const shown = render.response;
  const scoreSnapshot =
    shown?.batch_computed_at && shown.player_color === playerColor
      ? {
          modelVersion: shown.model_version,
          batchComputedAt: shown.batch_computed_at,
        }
      : null;

  return {
    view,
    pageStatus: render.pageStatus,
    appendStatus: render.appendStatus,
    error: render.error,
    canonicalLine: isCurrent ? render.canonicalLine : null,
    isSettled: isCurrent && render.isSettled,
    batchComputedAt: render.response?.batch_computed_at ?? null,
    scoresUpdating:
      render.response !== null && render.response === outdatedResponse,
    scoreSnapshot,
    checkScores,
    retry,
  };
}
