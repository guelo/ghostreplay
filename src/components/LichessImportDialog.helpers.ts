import type {
  LichessImportOutcome,
  LichessImportPeriod,
  LichessImportProblem,
} from "../services/lichessImport";
import type { LichessSkipReason } from "../utils/api";

export const IMPORT_PROBLEM_TEXT: Record<LichessImportProblem, string> = {
  invalid_username:
    "A Lichess username has 2 to 30 letters, digits, underscores or hyphens.",
  unknown_account: "No Lichess account with that name.",
  closed_account:
    "This Lichess account is closed, so its games can\u2019t be exported.",
  export_refused:
    "Lichess refused the export. Try again later or in another browser.",
  rate_limited: "Lichess is limiting requests. Try again later.",
  lichess_unavailable: "Lichess isn\u2019t responding. Try again in a minute.",
  connection_lost:
    "The connection to Lichess was lost. Import again to get the rest; no game is imported twice.",
  server_unavailable:
    "Ghost Replay isn\u2019t responding. Try again in a minute.",
  signed_out: "You were signed out. Sign in and import again.",
  account_changed:
    "The import stopped because the signed-in account changed.",
  stopped: "You stopped the import. Import again to get the rest.",
};

const UNREADABLE = "data that could not be read";

const SKIP_REASON_TEXT: Record<LichessSkipReason, string> = {
  not_standard: "not standard chess",
  unsupported_speed: "not blitz, rapid, classical or correspondence",
  not_finished: "aborted or not finished",
  not_a_player: "not played by this account",
  no_analysis: "no computer analysis",
  partly_analysed:
    "too long, because Lichess analyses only the first 150 moves",
  not_a_game: UNREADABLE,
  invalid_id: UNREADABLE,
  invalid_result: UNREADABLE,
  invalid_date: UNREADABLE,
  invalid_moves: UNREADABLE,
  invalid_analysis: UNREADABLE,
};

const games = (count: number) => (count === 1 ? "1 game" : `${count} games`);

/** One line per reason a person can tell apart, such as "2 games: not standard chess". */
export function skippedLines({ skipReasons }: LichessImportOutcome): string[] {
  const byText = new Map<string, number>();
  for (const [reason, count] of Object.entries(skipReasons)) {
    const text = SKIP_REASON_TEXT[reason as LichessSkipReason] ?? UNREADABLE;
    byText.set(text, (byText.get(text) ?? 0) + count);
  }
  return [...byText].map(([text, count]) => `${games(count)}: ${text}`);
}

/** What the run came to, below its counts. */
export function outcomeNotes(
  outcome: LichessImportOutcome,
  period: LichessImportPeriod,
): string[] {
  const { counts, problem } = outcome;
  const notes: string[] = [];
  if (problem) notes.push(IMPORT_PROBLEM_TEXT[problem]);
  if (outcome.uploadUnconfirmed) {
    notes.push("Some games may already be saved; import again to finish.");
  }
  if (outcome.unfinished) {
    notes.push(
      "Your Elo and opening scores may be out of date until you import again.",
    );
  }
  if (counts.failed > 0) {
    notes.push(`${games(counts.failed)} could not be saved. Import again to retry.`);
  }
  if (!problem && counts.found === 0) {
    notes.push(
      "Lichess has no analysed games for this period. Only games with a computer " +
        "analysis can be imported; you can request one on a game\u2019s Lichess page.",
    );
    if (period === "year") notes.push("To include older games, choose All time.");
  } else if (!problem && counts.imported === 0 && counts.failed === 0) {
    notes.push("There are no new games to import.");
  }
  if (!problem && counts.imported === 0 && counts.failed === 0) {
    notes.push(
      "Just requested an analysis? Lichess can take several minutes to list it.",
    );
  }
  if (counts.imported > 0 && !outcome.unfinished) {
    notes.push("Opening scores are being updated.");
  }
  if (outcome.rating !== null) notes.push(`Your Elo is ${outcome.rating}.`);
  return notes;
}
