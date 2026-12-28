import { describe, expect, it } from "vitest";
import type {
  OpponentTurnFacts,
  PlayerTurnFacts,
  ReplyFacts,
} from "../utils/api";
import { explainScore } from "./explainScore";

const replies = (
  counted: number,
  unpractised: number,
  other: Partial<ReplyFacts> = {},
): ReplyFacts => ({
  listed_by_book: true,
  book_transposes: false,
  counted,
  unpractised,
  met_outside_book: 0,
  met_transposing: 0,
  repeating: 0,
  finished: 0,
  finished_counted: 0,
  ...other,
});

const opponent: OpponentTurnFacts = {
  side: "opponent",
  replies: replies(11, 10),
  practised: [{ san: "Bg5", games: 6, met_here: true, quality: "good" }],
  practised_in_one_game: 0,
  practised_by_other_orders: 0,
  unexplored_beyond: false,
};

const move: PlayerTurnFacts["moves"][number] = {
  san: "e6",
  graded: 2,
  quality: "good",
  prepared: true,
  replies: replies(7, 5),
};

const player: PlayerTurnFacts = {
  side: "player",
  graded: 2,
  quality: "good",
  small_sample: true,
  moves: [move],
  prepared_moves: 1,
  repeating_moves: 0,
  book_continues: true,
  book_transposes: false,
  revisits: "high",
  above_best_move: false,
};

const say = (
  turn: OpponentTurnFacts | PlayerTurnFacts,
  fading: "unchanged" | "reduced" | null = null,
) =>
  explainScore(
    { status: "ok", turn, fading },
    // After 5...a6 White moves; after 6.Bg5 Black does.
    { ply: turn.side === "opponent" ? 10 : 11, playerColor: "black" },
  ).join(" ");

describe("explainScore", () => {
  it("says where practice is concentrated and what is untouched", () => {
    const text = say(opponent);
    expect(text).toContain("concentrated on 6. Bg5");
    expect(text).toContain("10 other book replies have no recorded responses");
  });

  it("does not claim missing book replies where the book lists none", () => {
    const text = say({
      ...opponent,
      replies: replies(2, 0, { listed_by_book: false }),
      practised_in_one_game: 1,
    });
    expect(text).toContain("The book lists no replies here");
    // The score pools these replies, so more games against this one are worth no more.
    expect(text).not.toContain("only one game");
    expect(text).not.toContain("no recorded responses");
    expect(text).not.toContain("same weight");
  });

  it("says that games which ended with the book count, up to the cap", () => {
    const pastBook = (finished: number, finished_counted: number) =>
      replies(1, 0, { listed_by_book: false, finished, finished_counted });

    const row = say({ ...opponent, replies: pastBook(40, 10) });
    expect(row).toContain("40 of your games ended here");
    expect(row).toContain("counts 10 of them, the most it can");

    const above = say({ ...player, moves: [{ ...move, replies: pastBook(6, 6) }] });
    expect(above).toContain("6 of your games ended after 6… e6.");
    expect(above).not.toContain("the most it can");

    expect(say({ ...opponent, replies: pastBook(0, 0) })).not.toContain("ended");

    // A server deployed after this client does not send the counts yet.
    const older: Partial<ReplyFacts> = pastBook(40, 10);
    delete older.finished;
    delete older.finished_counted;
    expect(say({ ...opponent, replies: older as ReplyFacts })).not.toMatch(
      /undefined|ended/,
    );
  });

  it("groups replies under the player's move", () => {
    const text = say(player);
    expect(text).toContain("You’ve played 6… e6 well twice.");
    expect(text).toContain("small sample");
    expect(text).toContain(
      "After 6… e6, most of White’s book replies are still unexplored (5 of 7).",
    );
  });

  it("tells poor moves from sparse practice", () => {
    const text = say({
      ...player,
      graded: 12,
      quality: "poor",
      small_sample: false,
      moves: [{ ...move, graded: 12, quality: "poor" }],
    });
    expect(text).toContain("usually lost ground");
    expect(text).toContain("better moves would help more");
    expect(text).not.toContain("small sample");
  });

  it("describes a leaf by its own evidence only", () => {
    const text = say({
      ...player,
      book_continues: false,
      revisits: null,
      moves: [{ ...move, replies: replies(0, 0, { listed_by_book: false }) }],
    });
    expect(text).toContain("rests on your moves in this position");
    expect(text).not.toMatch(/replies|unexplored/);
  });

  it("never denies practice that the score leaves out", () => {
    const outside = say({
      ...player,
      moves: [{ ...move, replies: replies(8, 8, { met_outside_book: 1 }) }],
    });
    expect(outside).not.toContain("no practice beyond");
    expect(outside).toContain("you’ve met 1 reply outside the book");

    const none = say({ ...player, moves: [{ ...move, replies: replies(8, 8) }] });
    expect(none).toContain("There’s no practice beyond 6… e6 yet.");
  });

  it("keeps transpositions apart from replies outside the book", () => {
    const text = say({
      ...opponent,
      replies: replies(11, 10, { met_transposing: 1, book_transposes: true }),
    });
    expect(text).toContain("1 reply that transposes to a book position");
    expect(text).not.toContain("outside the book");
  });

  it("does not end the book line where it continues by transposition", () => {
    const text = say({
      ...player,
      book_continues: false,
      book_transposes: true,
      revisits: null,
    });
    expect(text).toContain("continues here only by transposition");
    expect(text).not.toContain("book line ends");
  });

  it("does not say a reply was met when only its position was reached", () => {
    const text = say({
      ...opponent,
      practised: [{ ...opponent.practised[0], met_here: false }],
      practised_by_other_orders: 1,
    });
    expect(text).toContain("after 6. Bg5 only by other move orders");
    expect(text).not.toMatch(/concentrated|practised against/);
  });

  it("explains a repetition instead of counting zero replies", () => {
    const loop = replies(0, 0, { listed_by_book: false, repeating: 1 });
    for (const text of [
      say({ ...opponent, replies: loop, practised: [] }),
      say({ ...player, moves: [{ ...move, replies: loop }] }),
      say({ ...player, moves: [], prepared_moves: 0, repeating_moves: 1 }),
    ]) {
      expect(text).toContain("part of a repetition");
      expect(text).not.toMatch(/uses the 0|counts as prepared/);
    }
  });

  it("explains a score above its best move and shared weight", () => {
    const text = say({ ...player, prepared_moves: 2, above_best_move: true });
    expect(text).toContain("higher than the moves that follow");
    expect(text).toContain("Your 2 prepared moves share");
  });

  it("separates repeat visits from the Coverage figure", () => {
    expect(say({ ...player, revisits: "low" })).toContain(
      "Coverage counts a single visit in full",
    );
    expect(say(player)).not.toContain("Coverage");
  });

  it("mentions time away only when the server measured it", () => {
    const [off, unchanged, reduced] = [
      say(player),
      say(player, "unchanged"),
      say(player, "reduced"),
    ];
    expect(off).not.toMatch(/time/i);
    expect(unchanged).toContain("hasn’t lowered this score");
    expect(reduced).toContain("has lowered this score");
  });
});
