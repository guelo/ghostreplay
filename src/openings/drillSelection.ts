import { Chess } from "chess.js";
import type { DrillAssignment, DrillRouteMode, OpeningRootItem } from "../utils/api";

/** Matches backend/app/opening_limits.py::MAX_OPENING_LINE_PLY. */
export const MAX_DRILL_LINE_PLY = 80;

export type DrillSelection = {
  opening: OpeningRootItem;
  line: string[] | null;
  routeMode: DrillRouteMode;
};

export type TreeDrillTarget = {
  targetFen: string;
  line?: string[];
  displayName?: string | null;
  eco?: string | null;
};

export type DrillSetupNavigation = { playerColor: string } & (
  | { selection: DrillSelection }
  | { openingKey: string }
  | TreeDrillTarget
);

export type DrillLineValidation = { ok: true; targetFen: string } | { ok: false; reason: string };

const UCI_PATTERN = /^[a-h][1-8][a-h][1-8][qrbn]?$/;

function fourFieldFen(board: Chess): string {
  return board.fen().split(" ").slice(0, 4).join(" ");
}

/**
 * Client-side twin of backend/app/drill_steering.py::validate_drill_line: a
 * line the server would reject never guides a drill or abandons a live one.
 */
export function validateDrillLine(
  line: readonly string[] | null | undefined,
  targetFen?: string | null,
): DrillLineValidation {
  if (!Array.isArray(line) || !line.length) return { ok: false, reason: "This route has no moves to guide a drill." };
  if (line.length > MAX_DRILL_LINE_PLY) return { ok: false, reason: "This route is too long to guide a drill." };
  const illegal: DrillLineValidation = { ok: false, reason: "This route contains an illegal move." };
  const board = new Chess();
  const seen = new Set([fourFieldFen(board)]);
  for (const uci of line) {
    if (typeof uci !== "string" || !UCI_PATTERN.test(uci) || uci.slice(0, 2) === uci.slice(2, 4)) return illegal;
    let lan: string | null = null;
    try {
      lan = board.move({ from: uci.slice(0, 2), to: uci.slice(2, 4), promotion: uci.slice(4) || undefined }).lan;
    } catch {
      return illegal;
    }
    // chess.js drops a spurious promotion suffix (e2e4q -> e2e4); the server rejects it.
    if (lan !== uci) return illegal;
    const fen = fourFieldFen(board);
    if (seen.has(fen)) return { ok: false, reason: "This route revisits a position and cannot guide a drill." };
    seen.add(fen);
  }
  const reachedFen = fourFieldFen(board);
  if (targetFen !== undefined) {
    const mismatch: DrillLineValidation = { ok: false, reason: "This route does not reach the selected opening." };
    if (typeof targetFen !== "string") return mismatch;
    const fieldCount = targetFen.trim().split(/\s+/).length;
    if (fieldCount !== 4 && fieldCount !== 6) return mismatch;
    let target: string;
    try {
      target = fourFieldFen(new Chess(targetFen));
    } catch {
      return mismatch;
    }
    if (target !== reachedFen) return mismatch;
  }
  return { ok: true, targetFen: reachedFen };
}

/** A confirmed opening-tree pick: the opponent prefers the exact tree route. */
export function treeDrillSelection(target: TreeDrillTarget): DrillSelection | null {
  const validation = validateDrillLine(target.line, target.targetFen);
  if (!validation.ok || !target.line) return null;
  return {
    opening: {
      opening_key: validation.targetFen,
      opening_name: isNonEmptyString(target.displayName) ? target.displayName : "Custom line",
      opening_family: "",
      eco: typeof target.eco === "string" ? target.eco : null,
      depth: target.line.length,
    },
    line: [...target.line],
    routeMode: "prefer_line",
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.length > 0;
}

/**
 * Shape check for selections that cross an untrusted boundary (navigation
 * state, restored values). A malformed value is incomplete, never a crash.
 */
export function isCompleteDrillSelection(selection: unknown): selection is DrillSelection {
  if (!isRecord(selection) || !isRecord(selection.opening)) return false;
  const { opening, line, routeMode } = selection;
  const hasRoute = Array.isArray(line) && line.length > 0 && line.every((uci) => typeof uci === "string");
  return isNonEmptyString(opening.opening_key) && isNonEmptyString(opening.opening_name)
    && typeof opening.opening_family === "string"
    && (opening.eco === null || typeof opening.eco === "string")
    && typeof opening.depth === "number" && Number.isFinite(opening.depth)
    && (routeMode === "auto" ? line === null || hasRoute : routeMode === "prefer_line" && hasRoute);
}

const NAVIGATION_VARIANTS = ["selection", "openingKey", "targetFen"] as const;

/**
 * The single navigation variant a payload carries. Producers send exactly one;
 * a payload mixing them is ambiguous and is rejected outright, so a rejected
 * route can never fall back to a legacy key riding alongside it.
 */
function navigationVariant(nav: DrillSetupNavigation | undefined): DrillSetupNavigation | null {
  if (!isRecord(nav)) return null;
  const present = NAVIGATION_VARIANTS.filter((key) => key in nav);
  return present.length === 1 ? nav : null;
}

export function navigationDrillSelection(input: DrillSetupNavigation | undefined): DrillSelection | null {
  const nav = navigationVariant(input);
  if (!nav) return null;
  if ("selection" in nav) {
    const { selection } = nav;
    if (!isCompleteDrillSelection(selection)) return null;
    // Route-free automatic guidance is only valid for a registered opening, so
    // it resolves through the roots lookup (pendingNavigationOpeningKey).
    if (selection.line === null) return null;
    // Any supplied route, preferred or strict (off-book auto), must be one the
    // server accepts.
    const validation = validateDrillLine(selection.line, selection.opening.opening_key);
    if (!validation.ok || !selection.line) return null;
    return {
      ...selection,
      opening: { ...selection.opening, opening_key: validation.targetFen },
      line: [...selection.line],
    };
  }
  if ("targetFen" in nav) return treeDrillSelection(nav);
  return null;
}

/**
 * The registered-opening key a navigation must resolve through the roots list:
 * an explicit openingKey, a route-free automatic selection, or a legacy
 * FEN-only target without a route. A rejected route is never downgraded to
 * automatic guidance.
 */
export function pendingNavigationOpeningKey(input: DrillSetupNavigation | undefined): string | null {
  const nav = navigationVariant(input);
  if (!nav) return null;
  if ("selection" in nav) {
    const { selection } = nav;
    return isCompleteDrillSelection(selection) && selection.line === null && selection.routeMode === "auto"
      ? selection.opening.opening_key
      : null;
  }
  if ("openingKey" in nav) return isNonEmptyString(nav.openingKey) ? nav.openingKey : null;
  if (!("targetFen" in nav)) return null;
  const { line } = nav as { line?: unknown };
  const legacy = line === undefined || line === null || (Array.isArray(line) && line.length === 0);
  return legacy && isNonEmptyString(nav.targetFen) ? nav.targetFen : null;
}

/** A stored drill-prefs opening key, or null when absent or malformed. */
export function storedPrefsOpeningKey(prefs: unknown): string | null {
  return isRecord(prefs) && isNonEmptyString(prefs.openingKey) ? prefs.openingKey : null;
}

type StoredDrillSelection = {
  drillOpeningKey: string | null;
  drillOpeningName: string | null;
  drillOpeningMetadata: Pick<OpeningRootItem, "opening_family" | "eco" | "depth"> | null;
  drillLine: string[] | null;
  drillRouteMode: DrillRouteMode;
};

/** The position being drilled, which a scheduled drill puts below the chosen opening. */
export function storedDrillSelection(store: StoredDrillSelection): DrillSelection | null {
  if (!store.drillOpeningKey || !store.drillOpeningName || !store.drillOpeningMetadata) return null;
  return {
    opening: {
      opening_key: store.drillOpeningKey,
      opening_name: store.drillOpeningName,
      ...store.drillOpeningMetadata,
    },
    line: store.drillLine,
    routeMode: store.drillRouteMode,
  };
}

/** The opening the player chose. Restarts and settings use it, never the drilled reply. */
export function storedDrillAnchor(
  store: StoredDrillSelection & { drillAssignment: DrillAssignment | null },
): { openingKey: string | null; line: string[] | null; routeMode: DrillRouteMode; selection: DrillSelection | null } {
  if (!store.drillAssignment) {
    return {
      openingKey: store.drillOpeningKey,
      line: store.drillLine,
      routeMode: store.drillRouteMode,
      selection: storedDrillSelection(store),
    };
  }
  const { line, route_mode: routeMode, ...opening } = store.drillAssignment.anchor;
  return { openingKey: opening.opening_key, line, routeMode, selection: { opening, line, routeMode } };
}
