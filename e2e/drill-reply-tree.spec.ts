import { expect, test, type Locator, type Page } from "@playwright/test";
import { startSicilianDrillAsWhite } from "./fixtures/drill";

/**
 * The replies below a drill's opening, against the real backend (g-drill-reply-tree):
 * reading them after a drill, starting the next drill from them, and getting back to them
 * when that fails. The layout checks are the ones jsdom cannot make.
 *
 * Only the opponent's moves are scripted, so that the line is the same every time. /play
 * registers a fresh anonymous account, because a real drill writes data.
 */

const SIZES = [
  { width: 1280, height: 800 },
  { width: 1280, height: 620 },
  { width: 1000, height: 800 },
  { width: 768, height: 900 },
  { width: 660, height: 900 },
  { width: 659, height: 900 },
  { width: 360, height: 780 },
];

const REPLIES = [
  {
    uci: "d7d6",
    san: "d6",
    book_reply_fen: "rnbqkbnr/pp2pppp/3p4/2p5/4P3/5N2/PPPP1PPP/RNBQKB1R w KQkq -",
  },
  { uci: "c5d4", san: "cxd4" },
  { uci: "g8f6", san: "Nf6" },
];

const board = (page: Page) => page.locator(".chessboard-square-measure");
const moves = (page: Page) =>
  page.locator(".move-list-grid .move-button, .h-move-list__strip .h-move");
const tab = (page: Page, name: "Moves" | "Replies") => page.getByRole("tab", { name });
const button = (page: Page, name: string | RegExp) => page.getByRole("button", { name });
const tree = (page: Page) => page.getByRole("region", { name: "Replies" });

const play = async (page: Page, uci: string) => {
  const [from, to] = [uci.slice(0, 2), uci.slice(2, 4)].map((square) =>
    board(page).locator(`[data-square="${square}"]`),
  );
  // Pieces slide to a new position, and a click before they are there can be lost.
  await expect(from.locator("[data-piece]")).toHaveCount(1);
  await expect(board(page).locator('[data-piece][style*="translate"]')).toHaveCount(0);
  await from.click();
  await to.click();
};

/**
 * Wait for the opponent's reply. The app gives up on a check that takes too long and offers
 * a retry, which happens on a busy machine. Take it, as a player would.
 */
const waitForMoves = (page: Page, minimum: number) =>
  expect
    .poll(
      async () => {
        const retry = button(page, "Retry");
        if (await retry.isVisible()) {
          await retry.click({ timeout: 1_000 }).catch(() => {});
        }
        return moves(page).count();
      },
      { timeout: 60_000 },
    )
    .toBeGreaterThanOrEqual(minimum);

/** The board's place on the page, however far that is scrolled. */
const boardBox = (page: Page) =>
  board(page).evaluate((element) => {
    const { x, y, width, height } = element.getBoundingClientRect();
    return { x: x + window.scrollX, y: y + window.scrollY, width, height };
  });

const expectNoSidewaysScroll = async (page: Page) =>
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    ),
  ).toBe(0);

/** On screen once scrolled to, and not underneath or cut off by anything. */
const expectReachable = async (locator: Locator) => {
  await locator.scrollIntoViewIfNeeded();
  await expect(locator).toBeInViewport({ ratio: 0.9 });
  await locator.click({ trial: true });
};

/** At the opening of the drill, with White to move after 1.e4 c5. */
const startDrill = async (page: Page, viewport: { width: number; height: number }) => {
  const requests = { trees: 0, leaves: 0, starts: [] as Record<string, unknown>[] };
  page.on("request", (request) => {
    const url = request.url();
    if (url.endsWith("/reply-tree")) requests.trees += 1;
    if (url.endsWith("/abandon")) requests.leaves += 1;
    if (url.endsWith("/api/drills/start")) requests.starts.push(request.postDataJSON());
  });
  await page.setViewportSize(viewport);
  await page.goto("/play");
  await page.waitForFunction(
    () => localStorage.getItem("ghost_replay_token_v2") !== null,
    undefined,
    { timeout: 60_000 },
  );
  let asked = 0;
  await page.route("**/api/game/next-opponent-move", async (route) => {
    // The first one is the server's own way to the opening.
    const reply = REPLIES[asked - 1];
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
  await startSicilianDrillAsWhite(page, "Lenient");
  await play(page, "e2e4");
  await waitForMoves(page, 2);
  await expect(page.locator(".chess-start-error")).toContainText("Drill is live", {
    timeout: 60_000,
  });
  return requests;
};

/** 2.Nf3 d6 3.d4 cxd4 4.Nxd4 Nf6: three good moves, which clear the line. */
const clearLine = async (page: Page) => {
  for (const [index, uci] of ["g1f3", "d2d4", "f3d4"].entries()) {
    await play(page, uci);
    await waitForMoves(page, 4 + 2 * index);
  }
  await expect(button(page, "End & see replies")).toBeEnabled({ timeout: 60_000 });
};

const failNextStart = (page: Page) =>
  page.route(
    "**/api/drills/start",
    (route) => route.fulfill({ status: 503, json: { detail: "unavailable" } }),
    { times: 1 },
  );

test("a cleared drill opens its replies, which fit at every size", async ({ page }) => {
  test.setTimeout(240_000);
  const requests = await startDrill(page, SIZES[0]);
  await clearLine(page);
  // Two buttons in the strip must not squeeze the list out of the short column.
  await page.setViewportSize({ width: 660, height: 900 });
  expect((await page.locator(".move-list-container").boundingBox())!.height).toBeGreaterThan(
    100,
  );

  await button(page, "End & see replies").click();
  await expect(tab(page, "Replies")).toBeFocused({ timeout: 60_000 });
  await expect(tree(page)).toContainText("After 4.Nxd4", { timeout: 60_000 });
  expect(requests.leaves).toBe(1);
  expect(requests.starts).toHaveLength(1);

  await button(page, /^4\.\.\.Nf6/).click();
  await button(page, "Drill this reply").click();
  const preview = page.getByRole("group", { name: "Drill 4...Nf6" });
  await expect(preview).toContainText("2.Nf3 d6 3.d4 cxd4 4.Nxd4 Nf6");

  // The opponent is random, and some names are too long for their row at large text
  // (g-opponent-name-fit). That is not what is checked here.
  await page.addStyleTag({
    content: ".chess-panel__opponent .chess-meta-strong { min-width: 0; overflow: hidden; }",
  });
  for (const largeText of [false, true]) {
    await page.evaluate((isLarge) => {
      document.documentElement.style.fontSize = isLarge ? "150%" : "";
    }, largeText);
    for (const size of SIZES) {
      await test.step(`${size.width}x${size.height}${largeText ? ", large text" : ""}`, async () => {
        await page.setViewportSize(size);
        await tab(page, "Replies").click();
        const withReplies = await boardBox(page);
        await expectNoSidewaysScroll(page);
        // The selection stays, whichever way this width lays the replies out.
        await expect(preview).toBeVisible();
        await expectReachable(preview.getByRole("button", { name: "Start" }));
        await expectReachable(preview.getByRole("button", { name: "Cancel" }));
        const clipped = await tree(page)
          .locator(".reply-tree__status, .reply-tree__move, .reply-tree__count")
          .evaluateAll((items) =>
            items
              .filter((item) => item.scrollWidth > item.clientWidth + 1 && item.clientWidth > 1)
              .map((item) => item.textContent),
          );
        expect(clipped).toEqual([]);

        await tab(page, "Moves").click();
        expect(await boardBox(page)).toEqual(withReplies);
        await expectNoSidewaysScroll(page);
        await expectReachable(button(page, "Analyze"));
        await expectReachable(moves(page).first());
      });
    }
  }
  expect(requests.trees).toBe(1);
});

test("a missed drill comes back whole from a failed pick and from its analysis", async ({
  page,
}) => {
  test.setTimeout(240_000);
  const requests = await startDrill(page, SIZES[0]);
  await play(page, "g1f3");
  await waitForMoves(page, 4);
  // 3.g4 gives the pawn away.
  await play(page, "g2g4");
  const stop = page.getByRole("region", { name: /^Drill stopped/ });
  await expect(stop).toBeVisible({ timeout: 60_000 });
  const result = await stop.locator(".drill-stop-banner").innerText();

  await tab(page, "Replies").click();
  await button(page, /^2\.\.\.Nc6/).click({ timeout: 60_000 });
  await button(page, "Drill this reply").click();
  expect(requests.leaves).toBe(0);
  await failNextStart(page);
  const preview = page.getByRole("group", { name: "Drill 2...Nc6" });
  await preview.getByRole("button", { name: "Start" }).click();
  await expect(tree(page).getByRole("alert")).toBeVisible({ timeout: 60_000 });
  await expect(preview).toBeVisible();
  await expect(page.locator(".game-end-banner")).toHaveCount(0);
  await expect(page.locator(".opening-picker__trigger")).toHaveCount(0);

  await tab(page, "Moves").click();
  expect(await stop.locator(".drill-stop-banner").innerText()).toBe(result);
  await button(page, "Analyze").click();
  await expect(page).toHaveURL(/\/drill-analysis/);
  await expect(page.getByText("g4").first()).toBeVisible({ timeout: 60_000 });
  await button(page, "Return to drill").click();
  await expect(tab(page, "Moves")).toHaveAttribute("aria-selected", "true");
  expect(await stop.locator(".drill-stop-banner").innerText()).toBe(result);
  await tab(page, "Replies").click();
  await expect(preview).toBeVisible();
  expect(requests.trees).toBe(1);

  // The same pick, accepted this time: the real server checks the route and assigns it.
  await preview.getByRole("button", { name: "Start" }).click();
  await expect(tab(page, "Replies")).toHaveCount(0, { timeout: 60_000 });
  expect(requests.leaves).toBe(1);
  expect(requests.starts.at(-1)!.schedule).toMatchObject({
    kind: "explicit",
    reply: { uci: "b8c6" },
    focus: null,
  });
  await expect(page.getByRole("group", { name: "Moves to the drill" })).toContainText(
    "2.Nf3 Nc6",
  );
});

test("a focus stays on a phone until the player goes back to the opening", async ({
  page,
}) => {
  test.setTimeout(240_000);
  const phone = SIZES[SIZES.length - 1];
  const requests = await startDrill(page, phone);
  await clearLine(page);
  await button(page, "End & see replies").click();
  await expect(tab(page, "Replies")).toBeFocused({ timeout: 60_000 });
  // One decision at a time here, so go back up to the reply to practice below.
  await page
    .getByRole("navigation", { name: "Position in the replies" })
    .getByRole("button", { name: "Sicilian Defense" })
    .click({ timeout: 60_000 });
  await button(page, /^2\.\.\.d6/).click();
  await button(page, "Explore deeper from 2...d6").click();

  const focus = page.getByRole("group", { name: "Practice focus" });
  await expect(focus).toHaveCount(1, { timeout: 60_000 });
  await expect(focus).toContainText("2...d6");
  await expect(tab(page, "Replies")).toHaveCount(0);
  expect(requests.starts.at(-1)!.schedule).toMatchObject({
    kind: "next",
    focus: { line: ["e2e4", "c7c5", "g1f3", "d7d6"] },
  });
  await expectNoSidewaysScroll(page);
  await expectReachable(focus.getByRole("button", { name: "Back to Sicilian Defense" }));

  // The label is in the bar once there is one, open or closed, and only once.
  await play(page, "e2e4");
  const bar = page.locator(".openings-bar__panel > button");
  await expect(bar).toBeVisible({ timeout: 60_000 });
  await expect(focus).toHaveCount(1);
  const before = await boardBox(page);
  await bar.click();
  await expect(focus).toHaveCount(1);
  await expectReachable(focus.getByRole("button"));
  expect(await boardBox(page)).toEqual(before);

  const { starts, leaves } = structuredClone(requests);
  await focus.getByRole("button", { name: "Back to Sicilian Defense" }).click();
  await expect(focus).toHaveCount(0);
  expect(requests.starts).toHaveLength(starts.length);
  expect(requests.leaves).toBe(leaves);
});
