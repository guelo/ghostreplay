import { describe, expect, it } from "vitest";
import { fireEvent, render, screen, within } from "../../../test/utils";
import type {
  OpeningLineageItem,
  OpeningScoreDeltaItem,
} from "../../../utils/api";
import DrillFocusLabel from "./DrillFocusLabel";
import DrillVariationPill from "./DrillVariationPill";
import OpeningsBar from "./OpeningsBar";

const item = (
  opening_key: string,
  opening_name: string,
  moves: string[],
  score: number | null,
): OpeningLineageItem => ({
  opening_key,
  opening_name,
  opening_family: opening_name.split(":")[0],
  eco: null,
  depth: moves.length,
  score,
  confidence: null,
  coverage: null,
  sample_size: null,
  game_count: null,
  path: [],
  moves,
});

const lineage = [
  item("k1", "King's Pawn Game", ["e4"], 45),
  item("k2", "Sicilian Defense", ["e4", "c5"], 30),
  item("k3", "Sicilian Defense: Modern Variations", ["e4", "c5", "Nf3", "d6"], 12),
];

const change = (
  overrides: Partial<OpeningScoreDeltaItem>,
): OpeningScoreDeltaItem =>
  ({
    opening_key: "k3",
    opening_name: "Sicilian Defense: Modern Variations",
    before: 12,
    after: 31,
    is_new: false,
    ...overrides,
  }) as OpeningScoreDeltaItem;

const toggle = () => screen.getByRole("button", { expanded: false });
const openList = () => {
  fireEvent.click(toggle());
  return screen.getByRole("region", { name: "Openings played" });
};
const rows = (list: HTMLElement) => within(list).getAllByRole("listitem");

describe("OpeningsBar", () => {
  it("names the current opening in full, with its score and grade", () => {
    render(<OpeningsBar lineage={lineage} startPly={1} />);

    expect(toggle()).toHaveAccessibleName(
      "Current opening: Sicilian Defense: Modern Variations 12 Grade C",
    );
    expect(screen.queryByRole("region")).not.toBeInTheDocument();
  });

  it("lists every opening in the order played, the current one last", () => {
    render(<OpeningsBar lineage={lineage} startPly={1} />);
    const list = openList();

    expect(rows(list).map((row) => row.textContent)).toEqual([
      "1.e445AKing's Pawn Game",
      "1...c530BSicilian Defense",
      "2...d612CSicilian Defense: Modern Variations",
    ]);
    expect(
      rows(list).map((row) => row.getAttribute("aria-current")),
    ).toEqual([null, null, "true"]);
  });

  it("numbers moves from where the stored game starts", () => {
    render(
      <OpeningsBar lineage={[item("k", "Ruy Lopez", ["a6", "Ba4"], 20)]} startPly={6} />,
    );
    expect(rows(openList())[0]).toHaveTextContent(/^4\.Ba4/);
  });

  it("closes from the bar, from the layer over the graph, and with Escape", () => {
    render(<OpeningsBar lineage={lineage} startPly={1} />);
    const isOpen = () => screen.queryByRole("region") !== null;

    openList();
    fireEvent.click(screen.getByRole("button", { expanded: true }));
    expect(isOpen()).toBe(false);

    openList();
    fireEvent.click(screen.getByRole("button", { name: "Close openings" }));
    expect(isOpen()).toBe(false);

    openList();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(isOpen()).toBe(false);
    expect(toggle()).toHaveFocus();
  });

  it("keeps the drill's variation in view whether open or closed", () => {
    render(
      <OpeningsBar
        lineage={lineage}
        startPly={1}
        variationSlot={<DrillVariationPill label="2...d6" run={1} status={null} />}
      />,
    );
    const pill = () => screen.getByRole("group", { name: "Current variation" });

    expect(pill()).toHaveTextContent("2...d6");
    openList();
    expect(pill()).toHaveTextContent("2...d6");
  });

  it("has the drill's controls once, also while the open bar has a copy of itself", () => {
    render(
      <OpeningsBar
        lineage={lineage}
        startPly={1}
        variationSlot={
          <DrillFocusLabel move="2...d6" openingName="Sicilian" onBack={() => {}} />
        }
        variationPlaceholder={<DrillFocusLabel move="2...d6" openingName="Sicilian" />}
      />,
    );
    openList();
    expect(
      screen.getAllByRole("button", { name: "Back to Sicilian", hidden: true }),
    ).toHaveLength(1);
  });

  it("follows the game to a new opening while the list is open", () => {
    const { rerender } = render(
      <OpeningsBar lineage={lineage.slice(0, 2)} startPly={1} />,
    );
    const list = openList();
    rerender(<OpeningsBar lineage={lineage} startPly={1} />);

    expect(rows(list)).toHaveLength(3);
    expect(rows(list)[2]).toHaveAttribute("aria-current", "true");
    expect(rows(list)[1]).not.toHaveAttribute("aria-current");
  });

  it("tells a loading score from a missing one", () => {
    const unscored = lineage.map((entry) => ({ ...entry, score: null }));
    render(
      <OpeningsBar
        lineage={unscored}
        startPly={1}
        pendingScoreIndices={new Set([2])}
      />,
    );
    const list = openList();

    expect(rows(list)[1]).toHaveTextContent("No score");
    expect(rows(list)[2]).toHaveTextContent("Score loading");
  });

  it("shows the settled score after a change, even while others load", () => {
    render(
      <OpeningsBar
        lineage={lineage}
        startPly={1}
        scoreStatus="pending"
        scoreChanges={[change({})]}
      />,
    );
    expect(toggle()).toHaveAccessibleName(
      /31 Grade B Score increased by 19, now 31$/,
    );
  });

  it("marks only the openings whose score visibly changed", () => {
    render(
      <OpeningsBar
        lineage={lineage}
        startPly={1}
        scoreChanges={[
          change({ opening_key: "k1", before: 45, after: 41 }),
          change({ opening_key: "k2", before: 30.1, after: 30.4 }),
          change({}),
        ]}
      />,
    );
    const [first, second, third] = rows(openList());
    const mark = (row: HTMLElement) =>
      within(row).queryByRole("img", { name: /^Score (in|de)creased/ });

    expect(mark(first)).toHaveTextContent("▼ -4");
    expect(mark(second)).toBeNull();
    expect(mark(third)).toHaveTextContent("▲ +19");
  });
});
