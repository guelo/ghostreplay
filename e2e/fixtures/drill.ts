import { expect, type Page } from '@playwright/test'

type Tier = "Strict" | "Standard" | "Lenient";

/**
 * Start a real drill on the B20 Sicilian Defense root through the setup panel.
 *
 * Nothing here is mocked: /api/drills/start, the steered opponent reply and
 * /route-check all run against the backend. Two properties of this particular
 * root are what the drill-ending captures rest on:
 *
 * - It is depth 2 with WHITE to move (1.e4 c5), so the OPPONENT's steered reply
 *   is what reaches it. "Opening root reached. Drill is live." is written by the
 *   root confirmation and cleared by the next applied opponent move, so a root
 *   the player moves into holds it only until the reply lands — far too short
 *   for six sequential viewport captures. Reached by the opponent, it survives
 *   for as long as the player sits on their turn.
 * - The only route to it is 1.e4 c5, which makes 1.a3 unambiguously off-route.
 *
 * The list is filtered by ECO ("B20" narrows ~11k roots to 48 rows) rather than
 * by name, and "B20 — Sicilian Defense" is the unique exact label among them.
 *
 * The server practises replies below the chosen opening only where the player knows a
 * move that leads to one. As White here an account that has never played past 1.e4 c5
 * knows none, so the drill is the opening itself and both properties hold.
 *
 * The opponent is whichever bot the app samples around the player's rating. A
 * caller that needs a particular one pins it before calling this.
 */
export const startSicilianDrillAsWhite = (page: Page, tier: Tier): Promise<void> =>
  startSicilianDrill(page, "White", tier);

/**
 * The same opening from either side. As Black the opponent moves next at 1.e4 c5, so the
 * server always has a reply to assign and the drill goes on to it.
 */
export const startSicilianDrill = async (
  page: Page,
  side: "White" | "Black",
  tier: Tier,
): Promise<void> => {
  await page.getByRole("button", { name: "Drill" }).click();
  const trigger = page.locator(".opening-picker__trigger");
  // The openings graph is a process-wide singleton; first cold load is slow.
  await expect(trigger).toHaveText(/Select opening/, { timeout: 180_000 });

  await trigger.click();
  await page.locator(".opening-picker__search").fill("B20");
  await page
    .getByRole("option", { name: "B20 — Sicilian Defense", exact: true })
    .click();
  await expect(trigger).toContainText("Sicilian Defense");

  // Side is sticky in localStorage, so set it rather than trusting the default.
  await page
    .locator(".drill-field")
    .getByRole("button", { name: side })
    .click();
  await page
    .locator(".strictness-tier-grid")
    .getByRole("button", { name: tier })
    .click();
  await page.getByRole("button", { name: "Start Drill" }).click();
  // Not the name: a reply the server picked may have one of its own ("Sicilian: 2.d3").
  await expect(page.locator(".chess-status--drill")).toContainText("Drilling:", {
    timeout: 30_000,
  });
};
