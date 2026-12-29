import { useState } from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { GAME_COMPACT_QUERY } from "../../../styles/breakpoints";
import { NEW_REPLY_TREE_VIEW, type DrillReview } from "../../../stores/drillReviewStore";
import { makeReplyTree } from "../../../test/replyTreeFixture";
import { setMatchMedia } from "../../../test/setup";
import type { DrillReplyTree as Tree } from "../../../utils/api";
import DrillReplyTree from "./DrillReplyTree";

const actions = {
  onRefresh: vi.fn(),
  onBackToMoves: vi.fn(),
  onBackToOpening: vi.fn(),
  onDrillReply: vi.fn(),
  onExplore: vi.fn(),
};

type Props = Partial<React.ComponentProps<typeof DrillReplyTree>>;

const ready = (data: Tree): DrillReview["tree"] => ({ status: "ready", data });

const Harness = (props: Props) => {
  const [view, setView] = useState(NEW_REPLY_TREE_VIEW);
  return (
    <DrillReplyTree
      openingName="King's Pawn Game"
      tree={ready(makeReplyTree())}
      view={view}
      errorMessage={null}
      focusMove={null}
      hasFocus={false}
      exhaustedFocusFens={[]}
      disabled={false}
      onViewChange={(patch) => setView((current) => ({ ...current, ...patch }))}
      {...actions}
      {...props}
    />
  );
};

const button = (name: string | RegExp) => screen.getByRole("button", { name });
const maybeButton = (name: string | RegExp) => screen.queryByRole("button", { name });
const press = (name: string | RegExp) => fireEvent.click(button(name));

afterEach(() => {
  act(() => setMatchMedia(GAME_COMPACT_QUERY, false));
  for (const action of Object.values(actions)) action.mockReset();
});

describe("DrillReplyTree on a wide screen", () => {
  it("opens the way that was played and leaves the other choices closed", () => {
    render(<Harness />);
    expect(button(/^After 1\.\.\.e5 1\/2 cleared/)).toHaveAttribute("aria-expanded", "true");
    expect(button(/^After 1\.\.\.c5 0\/1 cleared/)).toHaveAttribute("aria-expanded", "false");
    expect(button(/^3\.Bb5/)).toBeInTheDocument();
    expect(maybeButton(/^2\.Nc3/)).toBeNull();
  });

  it("shows what was achieved and, separately, what to retry", () => {
    render(<Harness />);
    expect(button(/^2\.Nf3/)).toHaveTextContent("Cleared");
    expect(button(/^2\.Nf3/)).not.toHaveTextContent("Missed last time");
    expect(button(/^2\.Bc4/)).toHaveTextContent("New");
    expect(button(/^3\.Bb5/)).toHaveTextContent(/Best 2\/3.*Missed last time/);
    press(/^After 1\.\.\.c5/);
    expect(button(/^2\.Nc3/)).toHaveTextContent("Missed last time");
    expect(button(/^2\.Nc3/)).not.toHaveTextContent("New");
  });

  it("shortens moves without a choice, and lists each of them once opened", () => {
    render(<Harness />);
    press("Replies after 3.Bc4");
    const summary = button(/^3\.\.\.Bc5 4\.c3 Nf6 5\.d3/);
    expect(maybeButton(/^4\.c3/)).toBeNull();
    fireEvent.click(summary);
    expect(button(/^4\.c3/)).toBeInTheDocument();
    expect(button(/^5\.d3/)).toBeInTheDocument();
  });

  it("starts nothing until the moves have been shown and confirmed", () => {
    render(<Harness />);
    press(/^3\.Bb5/);
    press("Drill this reply");
    const preview = screen.getByRole("group", { name: "Drill 3.Bb5" });
    expect(preview).toHaveTextContent("1...e5 2.Nf3 Nc6 3.Bb5");
    expect(preview).toHaveFocus();
    expect(actions.onDrillReply).not.toHaveBeenCalled();

    press("Cancel");
    expect(button("Drill this reply")).toHaveFocus();
    expect(actions.onDrillReply).not.toHaveBeenCalled();

    press("Drill this reply");
    press("Start");
    expect(actions.onDrillReply).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ id: "r-bb5" }),
    );
  });

  it("explores from the reply that was selected", () => {
    render(<Harness />);
    press(/^2\.Nf3/);
    press("Explore deeper from 2.Nf3");
    expect(actions.onExplore).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ id: "r-nf3" }),
    );
  });

  it("explains a reply with nothing below it and only offers the way back", () => {
    render(<Harness />);
    press(/^2\.Bc4/);
    expect(maybeButton(/^Explore deeper/)).toBeNull();
    expect(screen.getByText(/no replies below 2\.Bc4/)).toBeInTheDocument();
    press("Back to King's Pawn Game");
    expect(actions.onBackToOpening).toHaveBeenCalledTimes(1);
    expect(actions.onExplore).not.toHaveBeenCalled();
  });

  it("stops offering a position the server found nothing below", () => {
    const tree = makeReplyTree();
    const { fen } = tree.groups[0].replies[0].focus_option!;
    render(<Harness tree={ready(tree)} exhaustedFocusFens={[fen]} />);
    press(/^2\.Nf3/);
    expect(button("Explore deeper from 2.Nf3")).toBeDisabled();
    expect(button("Drill this reply")).toBeEnabled();
    expect(button("Back to King's Pawn Game")).toBeEnabled();
  });

  it("says when a pick ends the current focus", () => {
    const tree = makeReplyTree();
    tree.groups[0].replies[1].within_focus = false;
    render(<Harness tree={ready(tree)} hasFocus focusMove="2.Nf3" />);
    press(/^2\.Bc4/);
    press("Drill this reply");
    expect(screen.getByRole("group", { name: "Drill 2.Bc4" })).toHaveTextContent(
      "outside your focus on 2.Nf3",
    );
    press("Cancel");
    press(/^3\.Bb5/);
    press("Drill this reply");
    expect(screen.getByRole("group", { name: "Drill 3.Bb5" })).not.toHaveTextContent(
      "outside your focus",
    );
  });

  it("still allows browsing while a drill is starting, but not another start", () => {
    render(<Harness disabled />);
    press(/^2\.Nf3/);
    expect(button("Drill this reply")).toBeDisabled();
    expect(button("Explore deeper from 2.Nf3")).toBeDisabled();
  });
});

describe("DrillReplyTree on a narrow screen", () => {
  const renderNarrow = (props: Props = {}) => {
    setMatchMedia(GAME_COMPACT_QUERY, true);
    return render(<Harness {...props} />);
  };

  it("shows the last decision played, with the way back to the opening", () => {
    renderNarrow();
    expect(button(/^3\.Bb5/)).toBeInTheDocument();
    expect(maybeButton(/^2\.Bc4/)).toBeNull();
    const crumbs = screen.getByRole("navigation");
    expect(within(crumbs).getByRole("button", { name: "1...e5 2.Nf3" })).toHaveAttribute(
      "aria-current",
      "step",
    );

    fireEvent.click(within(crumbs).getByRole("button", { name: "King's Pawn Game" }));
    expect(button(/^2\.Bc4/)).toBeInTheDocument();
    expect(button(/^After 1\.\.\.c5/)).toBeInTheDocument();
    expect(screen.queryByRole("navigation")).toBeNull();
  });

  it("goes one decision deeper at a time", () => {
    renderNarrow();
    press("Replies after 3.Bc4");
    expect(maybeButton(/^3\.Bb5/)).toBeNull();
    expect(button(/^3\.\.\.Bc5 4\.c3 Nf6 5\.d3/)).toBeInTheDocument();
  });

  it("stays at the same decision when a reply is selected or closed", () => {
    renderNarrow({
      tree: ready(makeReplyTree({ played_group_ids: ["g-e5", "g-nc6", "g-bc5"] })),
    });
    press(/^3\.\.\.Bc5 4\.c3 Nf6 5\.d3/);
    const last = button(/^5\.d3/);
    for (const isSelected of ["true", "false"]) {
      fireEvent.click(last);
      expect(last).toBeInTheDocument();
      expect(last).toHaveAttribute("aria-expanded", isSelected);
      expect(button(/^4\.c3/)).toBeInTheDocument();
    }
  });

  describe("inside a line without a choice", () => {
    /** 3...Bc5 4.c3 Nf6 5.d3 d6 6.O-O, with 5.d3 selected. */
    const selectInLine = () => {
      const tree = makeReplyTree();
      const last = tree.groups.at(-1)!;
      const [d3] = last.replies;
      tree.groups.push({
        ...last,
        id: "g-d6",
        parent_reply_id: d3.id,
        player_move: "5...d6",
        replies: [{ ...d3, id: "r-castle", san: "6.O-O" }],
      });
      d3.child_group_ids = ["g-d6"];
      renderNarrow({ tree: ready(tree) });
      press("Replies after 3.Bc4");
      press(/^3\.\.\.Bc5 4\.c3 Nf6 5\.d3 d6 6\.O-O/);
      press(/^5\.d3/);
    };

    it("keeps the rest of the line open when a reply is closed further down", () => {
      selectInLine();
      press("Replies after 4.c3");
      const selected = button(/^5\.d3/);
      expect(selected).toHaveAttribute("aria-expanded", "true");
      fireEvent.click(selected);
      expect(selected).toBeInTheDocument();
      expect(selected).toHaveAttribute("aria-expanded", "false");
      expect(button(/^6\.O-O/)).toBeInTheDocument();
    });

    it.each([
      ["closed", /^5\.d3/],
      ["left for another one", /^2\.Bc4/],
    ])("keeps the line open on a wider screen when the reply is %s", (_, next) => {
      selectInLine();
      act(() => setMatchMedia(GAME_COMPACT_QUERY, false));
      const selected = button(/^5\.d3/);
      press(next);
      expect(selected).toBeInTheDocument();
      expect(selected).toHaveAttribute("aria-expanded", "false");
    });
  });

  it("keeps the selection when the width changes", () => {
    renderNarrow();
    press(/^3\.Bb5/);
    act(() => setMatchMedia(GAME_COMPACT_QUERY, false));
    expect(button(/^3\.Bb5/)).toHaveAttribute("aria-expanded", "true");
    expect(button("Drill this reply")).toBeInTheDocument();

    // Somewhere else, while everything is in view.
    press(/^2\.Bc4/);
    act(() => setMatchMedia(GAME_COMPACT_QUERY, true));
    expect(button(/^2\.Bc4/)).toHaveAttribute("aria-expanded", "true");
  });
});

describe("DrillReplyTree without replies to show", () => {
  it("waits, and offers a retry when the read fails", () => {
    const { rerender } = render(<Harness tree={{ status: "loading", data: null }} />);
    expect(screen.getByRole("status")).toBeInTheDocument();
    rerender(<Harness tree={{ status: "error", data: null }} />);
    expect(screen.getByRole("alert")).toBeInTheDocument();
    press("Try again");
    expect(actions.onRefresh).toHaveBeenCalledTimes(1);
  });

  it("keeps the replies it has when a refresh fails", () => {
    render(<Harness tree={{ status: "error", data: makeReplyTree() }} />);
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(button(/^2\.Nf3/)).toBeInTheDocument();
  });

  it("explains an empty tree without a count", () => {
    render(
      <Harness
        tree={ready(
          makeReplyTree({
            groups: [],
            played_group_ids: [],
            empty_reason: "no_known_move",
          }),
        )}
      />,
    );
    expect(screen.queryByText(/0\/0/)).toBeNull();
    expect(screen.getByText(/haven't played a book move/)).toBeInTheDocument();
    press("Back to moves");
    expect(actions.onBackToMoves).toHaveBeenCalledTimes(1);
  });

  it("says when replies were left out", () => {
    const tree = makeReplyTree({ truncated: true, root_truncated: true });
    tree.groups[0].replies[1].children_truncated = true;
    render(<Harness tree={ready(tree)} />);
    expect(screen.getByText(/Some replies after 2\.Bc4/)).toBeInTheDocument();
    expect(screen.getByText(/Some moves from King's Pawn Game/)).toBeInTheDocument();
  });
});
