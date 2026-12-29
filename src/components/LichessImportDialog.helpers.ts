import type {
  LichessImportOutcome,
  LichessImportPeriod,
  LichessImportProblem,
} from "../services/lichessImport";
import type {
  LichessAccountImports,
  LichessRemoval,
  LichessSkipReason,
} from "../utils/api";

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

/** Also shown without the dialog, so it has to say what failed. */
export const removalProblemText = (problem: LichessImportProblem): string =>
  problem === "signed_out"
    ? "The games were not removed, because you were signed out. Sign in and try again."
    : "Ghost Replay didn\u2019t confirm that the games were removed. Try again; nothing is " +
      "removed twice.";

export const games = (count: number) => (count === 1 ? "1 game" : `${count} games`);

/** Such as "812 games from Player_1, 40 games from Other". */
export const importedSoFar = (accounts: LichessAccountImports[]): string =>
  accounts
    .map((account) => `${games(account.games)} from ${account.username}`)
    .join(", ");

/** What a removal came to. */
export function removalNotice(removal: LichessRemoval): string {
  const { removed_games: removed, removed_targets: targets, kept_targets: kept } = removal;
  const notes: string[] = [];
  // An earlier try can have worked without its answer arriving.
  if (removed === 0) notes.push("These games are already removed.");
  else if (targets === 0) notes.push(`Removed ${games(removed)}.`);
  else {
    const ghosts = targets === 1 ? "1 ghost target" : `${targets} ghost targets`;
    notes.push(`Removed ${games(removed)} and ${ghosts}.`);
  }
  if (removal.rating) notes.push(`Your Elo is ${removal.rating.rating}.`);
  if (removed > 0) notes.push("Opening scores are being updated.");
  if (kept > 0) {
    notes.push(
      `${kept === 1 ? "1 target stays" : `${kept} targets stay`}, because another game ` +
        "recorded the same mistake or you failed a review of " +
        `${kept === 1 ? "it" : "them"}.`,
    );
  }
  return notes.join(" ");
}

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
