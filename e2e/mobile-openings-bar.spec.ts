import { expect, test, type Locator, type Page } from "@playwright/test";
import { startSicilianDrill, startSicilianDrillAsWhite } from "./fixtures/drill";
import { startNewGameAsWhite } from "./fixtures/game";
import { waitForMoveCountAtLeast } from "./fixtures/moves";

/**
 * The openings played, on a phone (g-xzphb). Everything here is layout that jsdom cannot
 * check: the whole page on the smallest phone we design for, and a list that opens over
 * the graph without moving anything.
 *
 * The opponent's replies and the scores are scripted. The names come from the opening
 * book. No seeded login: a real game writes data.
 */

const VIEWPORT = { width: 360, height: 780 };

type Reply = { uci: string; san: string; book_reply_fen?: string };

const square = (page: Page, name: string) =>
  page.locator(`.chessboard-square-measure [data-square="${name}"]`);
const moves = (page: Page) => page.locator(".h-move-list__strip .h-move");
const bar = (page: Page) => page.locator(".openings-bar__panel > button");
const list = (page: Page) => page.getByRole("region", { name: "Openings played" });
const graph = (page: Page) => page.locator(".chess-graph-area .analysis-graph");

const play = async (page: Page, uci: string, movesAfter: number) => {
  await square(page, uci.slice(0, 2)).click();
  await square(page, uci.slice(2, 4)).click();
  await waitForMoveCountAtLeast(moves(page), movesAfter);
};

const box = async (locator: Locator) => {
  const found = await locator.boundingBox();
  if (!found) throw new Error("Expected a visible element");
  return { ...found, bottom: found.y + found.height };
};

const open = async (page: Page, path: string) => {
  await page.setViewportSize(VIEWPORT);
  await page.goto(path);
  await page.waitForFunction(
    () => localStorage.getItem("ghost_replay_token_v2") !== null,
    undefined,
    { timeout: 60_000 },
  );
};

/** Answer with these replies, after leaving the first `real` requests to the server. */
const scriptOpponent = async (page: Page, replies: Reply[], real = 0) => {
  let asked = 0;
  await page.route("**/api/game/next-opponent-move", async (route) => {
    const reply = replies[asked - real];
    asked += 1;
    if (!reply) return route.continue();
    const { book_reply_fen = null, ...move } = reply;
    await route.fulfill({
      json: {
        mode: "engine",
        move,
        target_blunder_id: null,
        target_blunder_srs: null,
        target_fen: null,
        decision_source: "backend_engine",
        drill_route: null,
        decision_id: `scripted-${asked}`,
        book_reply_fen,
      },
    });
  });
};

const scriptScores = (page: Page, score: number) =>
  page.route("**/api/session/*/openings", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    for (const item of body.lineage) item.score = score;
    await route.fulfill({ response, json: { ...body, score_status: "ready" } });
  });

/** The board, the controls, the bar and the graph, all on screen without scrolling. */
const expectWholePageOnScreen = async (page: Page) => {
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollHeight))
    .toBeLessThanOrEqual(VIEWPORT.height);
  expect((await box(graph(page))).height).toBeGreaterThanOrEqual(70);
};

const stationary = async (page: Page) => ({
  board: await box(page.locator(".chessboard-square-measure")),
  controls: await box(page.locator(".controls-row")),
  graph: await box(graph(page)),
});

const expectOpenAtCurrent = async (page: Page, name: string) => {
  const current = list(page).locator('[aria-current="true"]');
  await expect(current).toContainText(name);
  await expect(current).toBeInViewport({ ratio: 1 });
  const listBox = await box(list(page));
  expect(listBox.bottom).toBeLessThanOrEqual(VIEWPORT.height);
  expect((await box(current)).bottom).toBeLessThanOrEqual(listBox.bottom + 1);
  return listBox;
};

test("the longest opening name fits, and its list opens over the graph", async ({
  page,
}) => {
  const name =
    "Queen's Pawn Game: Accelerated London System, Steinitz Countergambit, Morris Countergambit Accepted";
  await open(page, "/game");
  await scriptOpponent(page, [
    { uci: "d7d5", san: "d5" },
    { uci: "c7c5", san: "c5" },
    { uci: "d5e4", san: "dxe4" },
  ]);
  await scriptScores(page, 26);
  await startNewGameAsWhite(page);
  await play(page, "d2d4", 2);
  await play(page, "c1f4", 4);
  await play(page, "e2e4", 6);

  await expect(bar(page)).toContainText(name);
  await expect(bar(page)).toContainText("26");
  await expect(bar(page).getByRole("img", { name: "Grade C" })).toBeVisible();
  await expectWholePageOnScreen(page);

  const before = await stationary(page);
  await bar(page).click();
  const listBox = await expectOpenAtCurrent(page, name);
  expect(await stationary(page)).toEqual(before);
  // At full height, with part of the row above in view, and room left on the graph.
  expect(listBox.height).toBe(160);
  const rows = list(page).getByRole("listitem");
  await expect(rows.nth(-2)).toBeInViewport();
  await expect(rows.nth(-2)).not.toBeInViewport({ ratio: 1 });
  expect(before.graph.x + before.graph.width - (listBox.x + listBox.width)).toBeCloseTo(
    112,
    0,
  );

  // A tap on the graph closes the list and selects nothing.
  await page.mouse.click(before.graph.x + before.graph.width - 60, before.graph.bottom - 20);
  await expect(list(page)).toHaveCount(0);
  await expect(page.locator(".board-return-live")).toHaveCount(0);
  expect(await stationary(page)).toEqual(before);

  await bar(page).click();
  await list(page).evaluate((element) => element.scrollTo(0, 0));
  await expect(rows.first()).toBeInViewport({ ratio: 1 });
  await page.keyboard.press("Escape");
  await expect(list(page)).toHaveCount(0);
  await expect(bar(page)).toBeFocused();
});

test("a cleared drill keeps the page on screen, and the list lifts over the moves", async ({
  page,
}) => {
  test.setTimeout(240_000);
  await open(page, "/play");
  await scriptOpponent(
    page,
    [
      {
        uci: "d7d6",
        san: "d6",
        book_reply_fen: "rnbqkbnr/pp2pppp/3p4/2p5/4P3/5N2/PPPP1PPP/RNBQKB1R w KQkq -",
      },
      { uci: "c5d4", san: "cxd4" },
      { uci: "g8f6", san: "Nf6" },
      {
        uci: "a7a6",
        san: "a6",
        book_reply_fen: "rnbqkb1r/1p2pppp/p2p1n2/8/3NP3/2N5/PPP2PPP/R1BQKB1R w KQkq -",
      },
    ],
    1,
  );
  await scriptScores(page, 32);
  await startSicilianDrillAsWhite(page, "Lenient");
  await play(page, "e2e4", 2);
  await expect(page.locator(".chess-start-error")).toContainText("Drill is live", {
    timeout: 60_000,
  });
  await expectWholePageOnScreen(page);

  // The graph's help opens upward, clear of the bar.
  const help = page.getByRole("button", {
    name: "What does the evaluation graph show?",
  });
  await help.click();
  const popup = page.getByRole("tooltip");
  await expect(popup).toBeInViewport({ ratio: 1 });
  const popupBox = await box(popup);
  const barBox = await box(bar(page));
  expect(popupBox.y).toBeLessThan(barBox.y);
  expect(
    await popup.evaluate(
      (element, [x, y]) => element.contains(document.elementFromPoint(x, y)),
      [popupBox.x + 20, barBox.y + barBox.height / 2],
    ),
  ).toBe(true);
  await expectWholePageOnScreen(page);
  await help.click();
  await expect(popup).toHaveCount(0);

  await play(page, "g1f3", 4);
  await expect(bar(page)).toContainText("Sicilian Defense: Modern Variations");
  const pill = page.getByRole("group", { name: "Current variation" });
  await expect(pill).toContainText("2...d6");
  await play(page, "d2d4", 6);
  await play(page, "f3d4", 8);
  await play(page, "b1c3", 10);
  await expect(page.locator(".drill-clear-strip")).toBeVisible({ timeout: 60_000 });
  await expectWholePageOnScreen(page);

  const before = await stationary(page);
  const closedTop = (await box(bar(page))).y;
  await bar(page).click();
  await expect(pill).toBeVisible();
  const listBox = await expectOpenAtCurrent(page, "Najdorf");
  expect(listBox.height).toBe(160);
  expect(await stationary(page)).toEqual(before);
  const openTop = (await box(bar(page))).y;
  expect(openTop).toBeLessThan(closedTop);
  expect(openTop).toBeGreaterThanOrEqual(before.controls.bottom);
});

test("a drill that stops with the list open lifts it only as far as the screen needs", async ({
  page,
}) => {
  test.setTimeout(240_000);
  await open(page, "/play");
  await startSicilianDrill(page, "Black", "Lenient");
  await waitForMoveCountAtLeast(moves(page), 1);
  await bar(page).click();
  await expect(list(page)).toBeVisible();

  // 1...a6 leaves the drill's only route.
  await play(page, "a7a6", 2);
  await expect(
    page.getByRole("region", { name: "Drill stopped — choose next action" }),
  ).toBeVisible({ timeout: 60_000 });
  await expect(list(page)).toBeVisible();

  /** How far the panel is lifted, and how far the list would otherwise run too low. */
  const lift = () =>
    page.evaluate(() => {
      const box = (selector: string) =>
        document.querySelector(selector)!.getBoundingClientRect();
      const lifted =
        box(".openings-bar__placeholder").top - box(".openings-bar__panel").top;
      const listBottom = box(".openings-bar__list").bottom + lifted;
      return {
        lifted: Math.round(lifted),
        needed: Math.max(0, Math.ceil(listBottom - (window.innerHeight - 10))),
      };
    });
  const scrollTo = (top: number) =>
    page.evaluate((y) => window.scrollTo({ top: y, behavior: "instant" }), top);

  await scrollTo(0);
  await expect.poll(async () => (await lift()).lifted).toBeGreaterThan(0);
  const atTop = await lift();

  await scrollTo(10_000);
  await expect
    .poll(async () => {
      const { lifted, needed } = await lift();
      return lifted - needed;
    })
    .toBe(0);
  expect((await lift()).lifted).toBeLessThan(atTop.lifted);

  await scrollTo(0);
  await expect.poll(lift).toEqual(atTop);
});
