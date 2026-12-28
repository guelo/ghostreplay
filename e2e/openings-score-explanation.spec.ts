import { randomUUID } from "node:crypto";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { Chess } from "chess.js";
import { apiURL } from "./env";

/** A new account with finished White games. The seeded accounts have no scores. */
async function signUpWithGames(
  page: Page,
  request: APIRequestContext,
  games: string[][],
) {
  const credentials = {
    username: `e2e_why_${randomUUID().slice(0, 12)}`,
    password: "e2e-pass-123",
  };
  let headers = {};
  const post = async (path: string, data: object) => {
    const response = await request.post(`${apiURL}${path}`, { data, headers });
    expect(response.ok(), `${path}: ${await response.text()}`).toBeTruthy();
    return response.json();
  };
  const { token } = await post("/api/auth/register", credentials);
  headers = { Authorization: `Bearer ${token}` };

  for (const sans of games) {
    const { session_id } = await post("/api/game/start", {
      engine_elo: 1500,
      player_color: "white",
    });
    const chess = new Chess();
    const moves = sans.map((san, ply) => {
      const fenBefore = chess.fen();
      chess.move(san);
      return {
        move_number: Math.floor(ply / 2) + 1,
        color: ply % 2 ? "black" : "white",
        move_san: san,
        fen_before: fenBefore,
        fen_after: chess.fen(),
        eval_delta: 0,
      };
    });
    await post(`/api/session/${session_id}/moves`, { moves });
    await post("/api/game/end", { session_id, result: "resign", pgn: chess.pgn() });
  }

  // Scores are rebuilt in the background. The first request also starts a first build.
  await expect
    .poll(
      async () => {
        const status = await request.get(
          `${apiURL}/api/openings/tree/status?player_color=white`,
          { headers },
        );
        const { state, scores_updating } = await status.json();
        return { state, scores_updating };
      },
      { timeout: 45_000 },
    )
    .toEqual({ state: "warm", scores_updating: false });

  await page.addInitScript(
    ([storedToken, storedCredentials]) => {
      localStorage.setItem("ghost_replay_token_v2", storedToken);
      localStorage.setItem("ghost_replay_credentials", storedCredentials);
    },
    [token, JSON.stringify(credentials)],
  );
}

/** "Why this score?" on /openings against the real scorer. */
test("explains the selected score on request and keeps the narrow column usable", async ({
  page,
  request,
}, testInfo) => {
  test.setTimeout(120_000);
  const requests: string[] = [];
  page.on("request", (sent) => {
    if (sent.url().includes("/score-explanation")) requests.push(sent.url());
  });
  await page.setViewportSize({ width: 360, height: 740 });
  await signUpWithGames(page, request, [
    ["e4", "e5", "Nf3", "Nc6", "Bb5"],
    ["e4", "e5", "Nf3", "Nc6", "Bb5"],
    ["e4", "c5", "Nf3"],
  ]);
  await page.goto("/openings?color=white");

  const card = page.locator(".tree-node-card--expanded");
  const toggle = card.getByRole("button", { name: "Why this score?" });
  await expect(toggle).toBeVisible();
  expect(requests).toEqual([]);

  const column = page.locator(".openings-tree-column", { has: card });
  const columnWidth = () =>
    column.evaluate((element) => element.getBoundingClientRect().width);
  const closedWidth = await columnWidth();

  await toggle.click();
  const facts = card.locator(".opening-score-explanation__panel li");
  // Games in other tests can change shared analysis these scores use. The panel then
  // waits for a rebuild before it explains them.
  const rebuilt = { timeout: 45_000 };
  await expect(facts.first()).toBeVisible(rebuilt);

  expect(await columnWidth()).toBe(closedWidth);
  expect(
    await card.evaluate((element) => element.scrollWidth - element.clientWidth),
  ).toBeLessThanOrEqual(0);
  await page.screenshot({ path: testInfo.outputPath("start-narrow.png") });

  // The next moves are still there to choose, and the new selection starts closed.
  await page
    .locator("button.tree-node-card--compact", { hasText: "e4" })
    .first()
    .click();
  await page.waitForURL(/[?&]move=/);
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await toggle.click();
  await expect(facts.first()).toBeVisible(rebuilt);

  const drill = card.getByRole("button", { name: /drill/i });
  await drill.scrollIntoViewIfNeeded();
  await expect(drill).toBeInViewport();
  await page.screenshot({ path: testInfo.outputPath("move-narrow.png") });
  await page.setViewportSize({ width: 1280, height: 900 });
  await expect(facts.first()).toBeVisible(rebuilt);
  await page.screenshot({ path: testInfo.outputPath("move-wide.png") });
});
