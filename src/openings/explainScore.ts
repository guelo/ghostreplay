import type {
  MoveQuality,
  OpeningPlayerColor,
  OpponentTurnFacts,
  PlayerTurnFacts,
  ReplyFacts,
  ScoreExplanation,
} from "../utils/api";
import { formatMoveLabel } from "./format";

/**
 * Turns the server's facts about one score into sentences.
 *
 * They describe the score as it stands. They never say that something raised or lowered
 * it, because one snapshot cannot show a change, and never give points per factor,
 * because the factors multiply.
 */
export function explainScore(
  { turn, fading }: ScoreExplanation,
  position: { ply: number; playerColor: OpeningPlayerColor },
): string[] {
  if (turn === null) return [];
  const label = (san: string) => formatMoveLabel(position.ply + 1, san);
  const opponent = position.playerColor === "white" ? "Black" : "White";
  const lines =
    turn.side === "opponent"
      ? explainOpponentTurn(turn, label)
      : explainPlayerTurn(turn, label, opponent);
  if (fading === "reduced") {
    lines.push("Time away from these positions has lowered this score.");
  } else if (fading === "unchanged") {
    lines.push("Time since you last practised hasn’t lowered this score.");
  }
  return lines;
}

type Label = (san: string) => string;

const times = (count: number) =>
  count === 1 ? "once" : count === 2 ? "twice" : `${count} times`;

const plural = (count: number, one: string, many: string) =>
  count === 1 ? one : many;

function listed(items: string[]): string {
  return items.length < 2
    ? items.join("")
    : `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;
}

/** Replies the player has met that the score leaves out, or null. */
function leftOutSentence(replies: ReplyFacts, after?: string): string | null {
  const { met_outside_book: outside, met_transposing: transposing } = replies;
  const total = outside + transposing;
  if (total === 0) return null;
  const kinds = [
    ...(outside > 0
      ? [`${outside} ${plural(outside, "reply", "replies")} outside the book`]
      : []),
    ...(transposing > 0
      ? [
          `${transposing} ${plural(transposing, "reply that transposes", "replies that transpose")} to a book position`,
        ]
      : []),
  ];
  const met = after ? `After ${after}, you’ve` : "You’ve";
  return `${met} met ${listed(kinds)}. Only replies the book lists for this move order count here.`;
}

function repeatingSentence({ repeating }: ReplyFacts, after?: string) {
  if (repeating === 0) return null;
  return `${repeating} ${plural(repeating, "reply", "replies")}${after ? ` after ${after}` : ""} ${plural(repeating, "is", "are")} part of a repetition, so the score leaves ${plural(repeating, "it", "them")} out.`;
}

/** Why replies met in games count although the book lists none, or that there are none. */
function unlistedSentence(replies: ReplyFacts, after?: string): string {
  const where = after ? `after ${after}` : "here";
  const book = replies.book_transposes
    ? `The book continues ${where} only by transposition`
    : `The book lists no replies ${where}`;
  return replies.counted === 0
    ? `${book}.`
    : `${book}, so the score uses the ${plural(replies.counted, "one reply", `${replies.counted} replies`)} you’ve met.`;
}

/** Games that ended where the book does, which the score counts beside the replies met. */
function finishedSentence(replies: ReplyFacts, after?: string): string | null {
  const { finished, finished_counted: counted } = replies;
  // Also when the server is older than this client and does not send the counts.
  if (!counted) return null;
  const ended = `${finished} of your games ended ${after ? `after ${after}` : "here, after a sound move"}.`;
  return counted < finished
    ? `${ended} The score counts ${counted} of them, the most it can, as ${plural(counted, "a game", "games")} played on well.`
    : `${ended} The score counts ${plural(counted, "it as a game", "them as games")} played on well.`;
}

const present = (lines: (string | null)[]) =>
  lines.filter((line): line is string => line !== null);

function explainOpponentTurn(turn: OpponentTurnFacts, label: Label): string[] {
  const lines: string[] = [];
  const { practised, practised_by_other_orders: transposed } = turn;
  const { counted, unpractised: untouched, listed_by_book: inBook } = turn.replies;
  const practisedCount = counted - untouched;

  if (!inBook) {
    lines.push(
      ...present([unlistedSentence(turn.replies), finishedSentence(turn.replies)]),
    );
  }

  const [most, second] = practised;
  const concentrated =
    most !== undefined &&
    counted > 1 &&
    most.games > 1 &&
    most.games >= 2 * (second?.games ?? 0);
  const metHere = practised.filter((reply) => reply.met_here);
  if (inBook && practisedCount > 0 && untouched === 0 && transposed === 0) {
    lines.push(
      counted === 1
        ? `You’ve practised against the only book reply, ${label(most.san)}.`
        : `You’ve practised against all ${counted} book replies.`,
    );
  } else if (concentrated && most.met_here) {
    lines.push(`Your practice is concentrated on ${label(most.san)}.`);
  } else if (metHere.length > 0 && counted > 1) {
    const names = metHere.map((reply) => label(reply.san));
    const more = practisedCount - transposed - names.length;
    lines.push(
      `You’ve practised against ${listed(more > 0 ? [...names, `${more} more`] : names)}.`,
    );
  }
  if (transposed > 0) {
    const names = practised
      .filter((reply) => !reply.met_here)
      .map((reply) => label(reply.san));
    const more = transposed - names.length;
    lines.push(
      `You’ve practised the ${plural(transposed, "position", "positions")} after ${listed(more > 0 ? [...names, `${more} more ${plural(more, "reply", "replies")}`] : names)} only by other move orders. That counts here too.`,
    );
  }

  if (untouched > 0) {
    const which = `${practisedCount > 0 ? "other " : ""}${inBook ? "book " : ""}`;
    lines.push(
      `${untouched} ${which}${plural(untouched, "reply has", "replies have")} no recorded responses yet.`,
    );
    if (inBook && counted > 1) {
      lines.push("Every book reply has the same weight.");
    }
  }

  // Where the book lists no replies, the score pools them, so more games against one
  // reply earn no more than games against any other.
  const once = inBook ? turn.practised_in_one_game : 0;
  if (once > 0) {
    lines.push(
      `You’ve practised the ${plural(once, "position", "positions")} after ${once} ${plural(once, "reply", "replies")} in only one game${once === 1 ? "" : " each"}. More games there would earn more credit.`,
    );
  }

  for (const reply of practised) {
    if (reply.quality === "poor") {
      lines.push(`Your moves after ${label(reply.san)} have usually lost ground.`);
    } else if (reply.quality === "mixed") {
      lines.push(`Your moves after ${label(reply.san)} have had mixed results.`);
    }
  }

  if (turn.unexplored_beyond) {
    lines.push("Further into these lines, most book replies are still unexplored.");
  }
  return [
    ...lines,
    ...present([
      leftOutSentence(turn.replies),
      repeatingSentence(turn.replies),
    ]),
  ];
}

function playedSentence(move: string, count: number, quality: MoveQuality) {
  switch (quality) {
    case "good":
      return `You’ve played ${move} well ${times(count)}.`;
    case "mixed":
      return `You’ve played ${move} ${times(count)}, with mixed results.`;
    case "poor":
      return `You’ve played ${move} ${times(count)} and ${count === 1 ? "" : "usually "}lost ground.`;
  }
}

function continuationSentences(
  { replies }: PlayerTurnFacts["moves"][number],
  name: string,
  opponent: string,
): string[] {
  const { counted, unpractised: untouched } = replies;
  const leftOut = leftOutSentence(replies, name);
  let main: string;
  if (!replies.listed_by_book) {
    main =
      counted > 0 && untouched === counted
        ? `You’ve met ${counted} ${plural(counted, "reply", "replies")} to ${name}, but have no recorded responses yet.`
        : unlistedSentence(replies, name);
  } else if (counted === 0) {
    // Every book reply repeats, which the last sentence says.
    return present([leftOut, repeatingSentence(replies, name)]);
  } else if (untouched === counted) {
    main = leftOut
      ? `None of ${opponent}’s book replies to ${name} has a recorded response yet.`
      : `There’s no practice beyond ${name} yet.`;
  } else if (untouched === 0) {
    main = `After ${name}, you’ve practised ${counted === 1 ? `${opponent}’s only book reply` : `all ${counted} of ${opponent}’s book replies`}.`;
  } else if (untouched * 2 > counted) {
    main = `After ${name}, most of ${opponent}’s book replies are still unexplored (${untouched} of ${counted}).`;
  } else {
    main = `After ${name}, ${untouched} of ${opponent}’s ${counted} book replies ${plural(untouched, "is", "are")} still unexplored.`;
  }
  return present([
    main,
    finishedSentence(replies, name),
    leftOut,
    repeatingSentence(replies, name),
  ]);
}

function bookEndSentence(turn: PlayerTurnFacts, followed: boolean): string {
  if (turn.book_transposes) {
    return followed
      ? "The book continues here only by transposition. What follows your moves here still counts."
      : "The book continues here only by transposition, so the score rests on your moves in this position.";
  }
  return followed
    ? "The book line ends here. What follows your moves here still counts."
    : "The book line ends here, so the score rests on your moves in this position.";
}

function explainPlayerTurn(
  turn: PlayerTurnFacts,
  label: Label,
  opponent: string,
): string[] {
  const lines: string[] = [];

  for (const move of turn.moves) {
    if (move.quality !== null) {
      lines.push(playedSentence(label(move.san), move.graded, move.quality));
    }
  }
  if (turn.graded === 0) {
    lines.push(
      "None of your moves in this position has been graded yet, so the score assumes little.",
    );
  } else if (turn.small_sample) {
    lines.push("That’s a small sample, so the score stays cautious.");
  } else if (turn.quality !== "good") {
    lines.push(
      "That’s enough practice to judge: better moves would help more than extra repetitions.",
    );
  }

  const prepared = turn.moves.filter((move) => move.prepared);
  if (!turn.book_continues) {
    if (turn.repeating_moves === 0 || turn.prepared_moves > 0) {
      lines.push(
        bookEndSentence(
          turn,
          prepared.some((move) => move.replies.counted > 0),
        ),
      );
    }
  } else if (turn.prepared_moves === 0 && turn.repeating_moves === 0) {
    lines.push(
      "No move of yours counts as prepared here yet. It takes one accurate try, or two tries.",
    );
  }
  for (const move of prepared) {
    const { counted, repeating } = move.replies;
    if (!turn.book_continues && counted === 0 && repeating === 0) continue;
    lines.push(...continuationSentences(move, label(move.san), opponent));
  }
  if (turn.repeating_moves > 0) {
    lines.push(
      `${turn.repeating_moves} of your moves here ${plural(turn.repeating_moves, "is", "are")} part of a repetition, so the score leaves out what follows ${plural(turn.repeating_moves, "it", "them")}.`,
    );
  }
  if (turn.prepared_moves > 1) {
    lines.push(
      `Your ${turn.prepared_moves} prepared moves share this part of the score, weighted by how often you play each.`,
    );
  }

  if (turn.revisits === "low" || turn.revisits === "partial") {
    lines.push(
      `The score is held down because ${turn.revisits === "low" ? "most" : "part"} of the book after this position hasn’t been reached in several games. Coverage counts a single visit in full, so it can look higher.`,
    );
  }
  if (turn.above_best_move) {
    lines.push(
      "It can still be higher than the moves that follow, because your own move here counts separately.",
    );
  }
  return lines;
}
