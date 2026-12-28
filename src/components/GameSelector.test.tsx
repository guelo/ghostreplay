import type { ComponentProps } from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import GameSelector from "./GameSelector";
import { formatShortDate, resultClass, resultLabel } from "./GameSelector.helpers";
import type { HistoryGame } from "../utils/api";

function makeGame(overrides: Partial<HistoryGame>): HistoryGame {
  return {
    session_id: "s1",
    started_at: "2026-06-05T10:00:00Z",
    ended_at: "2026-06-05T11:00:00Z",
    result: "checkmate_win",
    source: "ghostreplay",
    external_url: null,
    engine_elo: 1500,
    opponent_name: null,
    opponent_rating: null,
    player_color: "white",
    opening_name: "Sicilian Defense",
    summary: {
      total_moves: 40,
      blunders: 1,
      mistakes: 2,
      inaccuracies: 3,
      average_centipawn_loss: 20,
      accuracy: 80,
    },
    ...overrides,
  };
}

const importedGame = (overrides: Partial<HistoryGame> = {}) =>
  makeGame({
    session_id: "imported",
    result: "win",
    source: "lichess",
    external_url: "https://lichess.org/game/abcd1234/white",
    engine_elo: null,
    opponent_name: "some_opponent",
    opponent_rating: 1712,
    ...overrides,
  });

type Props = ComponentProps<typeof GameSelector>;

function selector({
  selectedId = null,
  ...props
}: Partial<Props> & { games: HistoryGame[]; selectedId?: string | null }) {
  return (
    <GameSelector
      selectedGame={props.games.find((g) => g.session_id === selectedId) ?? null}
      onChange={() => {}}
      status="ready"
      source="all"
      showSourceFilter={false}
      onSourceChange={() => {}}
      hasOlder={false}
      olderStatus="idle"
      onLoadOlder={() => {}}
      {...props}
    />
  );
}

describe("formatShortDate", () => {
  it("formats en-US as mm/dd/yy", () => {
    const orig = Date.prototype.toLocaleDateString;
    const spy = vi
      .spyOn(Date.prototype, "toLocaleDateString")
      .mockImplementation(function (this: Date, _locale, opts) {
        return orig.call(this, "en-US", opts);
      });
    expect(formatShortDate("2026-06-05T11:00:00Z")).toMatch(/06\/05\/26/);
    spy.mockRestore();
  });

  it("formats en-GB as dd/mm/yy", () => {
    const orig = Date.prototype.toLocaleDateString;
    const spy = vi
      .spyOn(Date.prototype, "toLocaleDateString")
      .mockImplementation(function (this: Date, _locale, opts) {
        return orig.call(this, "en-GB", opts);
      });
    expect(formatShortDate("2026-06-05T11:00:00Z")).toMatch(/05\/06\/26/);
    spy.mockRestore();
  });
});

describe("resultClass", () => {
  it("maps results to win/loss/draw", () => {
    expect(resultClass("checkmate_win")).toBe("win");
    expect(resultClass("checkmate_loss")).toBe("loss");
    expect(resultClass("resign")).toBe("loss");
    expect(resultClass("draw")).toBe("draw");
  });

  it("knows the results of imported games", () => {
    expect([resultLabel("win"), resultClass("win")]).toEqual(["Win", "win"]);
    expect([resultLabel("loss"), resultClass("loss")]).toEqual(["Loss", "loss"]);
  });
});

describe("GameSelector", () => {
  it("shows opening name and no move count in rows", async () => {
    const user = userEvent.setup();
    const games = [
      makeGame({ session_id: "s1", opening_name: "Sicilian Defense" }),
    ];
    render(selector({ games, selectedId: "s1" }));

    await user.click(screen.getByRole("button"));
    const option = screen.getByRole("option");
    expect(within(option).getByText("Sicilian Defense")).toBeInTheDocument();
    expect(option.textContent).not.toMatch(/moves/i);
  });

  it("renders '—' when opening name is null", async () => {
    const user = userEvent.setup();
    const games = [makeGame({ session_id: "s1", opening_name: null })];
    render(selector({ games, selectedId: "s1" }));

    await user.click(screen.getByRole("button"));
    expect(within(screen.getByRole("option")).getByText("—")).toBeInTheDocument();
  });

  it("names the opponent of an imported game", async () => {
    const user = userEvent.setup();
    const games = [
      makeGame({ session_id: "played" }),
      importedGame(),
      importedGame({ session_id: "unrated", opponent_rating: null }),
    ];
    render(selector({ games, selectedId: "imported" }));
    const trigger = screen.getByRole("button");
    expect(trigger).toHaveTextContent("Win vs some_opponent");
    // The Lichess link beside the trigger says where the game is from.
    expect(trigger).not.toHaveTextContent(/1712|Lichess/);
    await user.click(trigger);

    const [played, rated, unrated] = screen.getAllByRole("option");
    expect(played).toHaveTextContent("Win vs 1500");
    expect(played).not.toHaveTextContent("Lichess");
    expect(rated).toHaveTextContent("Win vs some_opponent (1712)");
    expect(rated).toHaveTextContent("Lichess");
    expect(unrated).toHaveTextContent("Win vs some_opponent");
    expect(unrated).not.toHaveTextContent(/\(|null/);
  });

  it("applies win/loss/draw color classes", async () => {
    const user = userEvent.setup();
    const games = [
      makeGame({ session_id: "w", result: "checkmate_win" }),
      makeGame({ session_id: "l", result: "resign" }),
      makeGame({ session_id: "d", result: "draw" }),
    ];
    render(selector({ games, selectedId: "w" }));
    await user.click(screen.getByRole("button"));

    const options = screen.getAllByRole("option");
    expect(options[0].className).toMatch(/custom-dropdown__row-inner--win/);
    expect(options[1].className).toMatch(/custom-dropdown__row-inner--loss/);
    expect(options[2].className).toMatch(/custom-dropdown__row-inner--draw/);
  });

  it("does not fire onChange while navigating with arrow keys (only on Enter)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const games = [
      makeGame({ session_id: "s1" }),
      makeGame({ session_id: "s2", opening_name: "French Defense" }),
      makeGame({ session_id: "s3", opening_name: "Caro-Kann Defense" }),
    ];
    render(selector({ games, selectedId: "s1", onChange }));

    const trigger = screen.getByRole("button");
    trigger.focus();
    await user.keyboard("{ArrowDown}"); // open, active = s1
    await user.keyboard("{ArrowDown}"); // active = s2
    expect(onChange).not.toHaveBeenCalled();

    await user.keyboard("{Enter}"); // confirm s2
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(onChange).toHaveBeenCalledWith("s2");
  });

  it("Escape closes the popup without selecting", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const games = [makeGame({ session_id: "s1" }), makeGame({ session_id: "s2" })];
    render(selector({ games, selectedId: "s1", onChange }));

    const trigger = screen.getByRole("button");
    await user.click(trigger);
    expect(screen.getByRole("listbox")).toBeInTheDocument();

    await user.keyboard("{ArrowDown}{Escape}");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("fires onChange when an option is selected", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const games = [
      makeGame({ session_id: "s1" }),
      makeGame({ session_id: "s2", opening_name: "French Defense" }),
    ];
    render(selector({ games, selectedId: "s1", onChange }));

    await user.click(screen.getByRole("button"));
    await user.click(screen.getByText("French Defense"));
    expect(onChange).toHaveBeenCalledWith("s2");
  });

  describe("filter and older games", () => {
    const games = [
      makeGame({ session_id: "s1" }),
      makeGame({ session_id: "s2", opening_name: "French Defense" }),
    ];
    const withControls = { showSourceFilter: true, hasOlder: true };

    it("still selects games with the keyboard", async () => {
      const user = userEvent.setup();
      const onChange = vi.fn();
      render(selector({ games, selectedId: "s1", onChange, ...withControls }));
      screen.getByRole("button").focus();
      await user.keyboard("{ArrowDown}{ArrowDown}{Enter}");
      expect(onChange).toHaveBeenCalledExactlyOnceWith("s2");
    });

    it("starts at the first game when the selected one is not listed", async () => {
      const user = userEvent.setup();
      const onChange = vi.fn();
      const selectedGame = importedGame();
      render(selector({ games, selectedGame, onChange }));
      const trigger = screen.getByRole("button");
      expect(trigger).toHaveTextContent("some_opponent");
      trigger.focus();
      await user.keyboard("{ArrowDown}{Enter}");
      expect(onChange).toHaveBeenCalledExactlyOnceWith("s1");
    });

    it("loads older games once per click burst, outside the listbox, and stays open", async () => {
      const user = userEvent.setup();
      const onLoadOlder = vi.fn();
      const props = { games, selectedId: "s1", onLoadOlder, hasOlder: true };
      const { rerender } = render(selector(props));
      await user.click(screen.getByRole("button"));
      const button = screen.getByRole("button", { name: "Load older games" });
      expect(screen.getByRole("listbox")).not.toContainElement(button);

      await user.click(button);
      rerender(selector({ ...props, olderStatus: "loading" }));
      await user.click(button);
      expect(onLoadOlder).toHaveBeenCalledTimes(1);
      expect(button).toHaveFocus();

      // The last page: the button goes away and the keyboard is back on the list.
      rerender(selector({ ...props, hasOlder: false }));
      expect(screen.getByRole("listbox")).toBeInTheDocument();
      expect(screen.getByRole("button")).toHaveFocus();
    });

    it("keeps the highlighted game when newer ones are put in front", async () => {
      const user = userEvent.setup();
      const onChange = vi.fn();
      const props = { games, selectedId: "s1", onChange };
      const { rerender } = render(selector(props));
      screen.getByRole("button").focus();
      await user.keyboard("{ArrowDown}{ArrowDown}");
      rerender(selector({ ...props, games: [makeGame({ session_id: "s0" }), ...games] }));
      await user.keyboard("{Enter}");
      expect(onChange).toHaveBeenCalledExactlyOnceWith("s2");
    });

    it("closes on Escape from the footer and returns to the trigger", async () => {
      const user = userEvent.setup();
      render(selector({ games, selectedId: "s1", hasOlder: true }));
      const trigger = screen.getByRole("button");
      await user.click(trigger);
      screen.getByRole("button", { name: "Load older games" }).focus();
      await user.keyboard("{Escape}");
      expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
      expect(trigger).toHaveFocus();
    });

    it("keeps the filter when it leaves no games", async () => {
      const user = userEvent.setup();
      const onSourceChange = vi.fn();
      render(
        selector({
          games: [],
          selectedGame: games[0],
          source: "lichess",
          showSourceFilter: true,
          onSourceChange,
        }),
      );
      await user.click(screen.getByRole("button"));
      expect(screen.getByText("No Lichess games yet")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Lichess" })).toHaveAttribute(
        "aria-pressed",
        "true",
      );
      await user.click(screen.getByRole("button", { name: "All" }));
      expect(onSourceChange).toHaveBeenCalledExactlyOnceWith("all");
    });
  });
});
