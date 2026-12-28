import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

vi.mock("../analytics/posthog", () => ({ captureEvent: vi.fn() }));

import { AUTH_STORAGE_KEYS } from "../contexts/authStorage";
import { __resetAuthRenewalForTests } from "../utils/api";
import {
  allImported,
  json,
  lichessGames,
  ndjson,
  signInAs,
  type ImportRequest,
} from "../test/lichess";
import LichessImportDialog from "./LichessImportDialog";

let imports: { last_username: string | null; external_ids: string[] };
let lookup: () => Response;
let exported: () => Response | Promise<Response>;
let rating: number | null;
let posts: NonNullable<ImportRequest["body"]>[];
let lichessUrls: string[];

const PLAYER = {
  username: "Player_1",
  perfs: { blitz: { rating: 1650 }, rapid: { rating: 1720 } },
  count: { all: 321 },
  createdAt: Date.UTC(2019, 5, 1),
};

beforeEach(() => {
  __resetAuthRenewalForTests();
  signInAs(1);
  imports = { last_username: null, external_ids: [] };
  lookup = () => json(PLAYER);
  exported = () => new Response(ndjson(lichessGames(2)));
  rating = 1540;
  posts = [];
  lichessUrls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      if (url.startsWith("https://lichess.org/")) {
        lichessUrls.push(url);
        return url.includes("/api/user/") ? lookup() : exported();
      }
      if (init?.method !== "POST") return json(imports);
      const body = JSON.parse(String(init.body));
      posts.push(body);
      const answer = allImported(body);
      return json(rating === null ? { ...answer, rating: null } : answer);
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.removeItem(AUTH_STORAGE_KEYS.token);
});

const setup = () => {
  const props = {
    onStart: vi.fn(),
    onEnd: vi.fn(),
    onAccountChanged: vi.fn(),
    onClose: vi.fn(),
  };
  const user = userEvent.setup();
  const view = render(<LichessImportDialog userId={1} {...props} />);
  const submit = async (name?: string) => {
    if (name !== undefined) {
      const field = screen.getByLabelText("Lichess username");
      await user.clear(field);
      await user.type(field, name);
    }
    await user.click(screen.getByRole("button", { name: "Continue" }));
  };
  const click = (name: string) => user.click(screen.getByRole("button", { name }));
  return { ...props, user, view, submit, click };
};

describe("LichessImportDialog", () => {
  it("uploads nothing before a new account is confirmed", async () => {
    const { submit, click, onEnd } = setup();
    await submit("player_1");

    expect(
      await screen.findByRole("dialog", { name: "Import games of Player_1?" }),
    ).toBeInTheDocument();
    for (const fact of ["1650", "1720", "321", "2019"]) {
      expect(screen.getByText(fact)).toBeInTheDocument();
    }
    expect(screen.getByRole("link", { name: /profile/ })).toHaveAttribute(
      "href",
      "https://lichess.org/@/Player_1",
    );
    expect(screen.getByText(/count toward your Elo/)).toBeInTheDocument();
    expect(lichessUrls).toHaveLength(1);
    expect(posts).toEqual([]);

    await click("Import");
    expect(await screen.findByText("Your Elo is 1540.")).toBeInTheDocument();
    expect(screen.getByText("Opening scores are being updated.")).toBeInTheDocument();
    expect(posts).toMatchObject([{ username: "Player_1", final: true }]);
    expect(onEnd).toHaveBeenCalledWith(
      expect.objectContaining({ uploadAttempted: true }),
    );
  });

  it("goes back to the name without uploading", async () => {
    imports = { last_username: "Someone", external_ids: ["abcd0001"] };
    const { submit, click, onStart, user } = setup();
    const field = screen.getByLabelText<HTMLInputElement>("Lichess username");
    await waitFor(() => expect(field).toHaveValue("Someone"));
    // The last-used name is selected, so typing replaces it.
    await user.keyboard("player_1");
    expect(field).toHaveValue("player_1");
    await submit();
    expect(
      await screen.findByText("Your last import was from Someone."),
    ).toBeInTheDocument();
    await click("Change name");
    expect(screen.getByLabelText("Lichess username")).toHaveValue("player_1");
    expect(onStart).not.toHaveBeenCalled();
    expect(posts).toEqual([]);
  });

  it("does not ask again about the last-used account, however it is spelled", async () => {
    imports = { last_username: "PLAYER_1", external_ids: [] };
    const { submit } = setup();
    await waitFor(() =>
      expect(screen.getByLabelText("Lichess username")).toHaveValue("PLAYER_1"),
    );
    await submit();
    expect(await screen.findByText("Your Elo is 1540.")).toBeInTheDocument();
  });

  it("reports a wrong name in the form", async () => {
    lookup = () => json({}, 404);
    const { submit } = setup();
    await submit("player_1");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "No Lichess account with that name.",
    );
    expect(screen.getByRole("button", { name: "Continue" })).toBeInTheDocument();
  });

  it("does not call the user unknown when only the export answers 404", async () => {
    imports = { last_username: "Player_1", external_ids: [] };
    exported = () => json({}, 404);
    const { submit } = setup();
    await submit("Player_1");
    expect(await screen.findByText(/Lichess refused the export/)).toBeInTheDocument();
    expect(screen.queryByText(/No Lichess account/)).not.toBeInTheDocument();
    expect(screen.queryByText(/no analysed games/)).not.toBeInTheDocument();
  });

  it("suggests all time and a delay when the last 12 months are empty", async () => {
    imports = { last_username: "Player_1", external_ids: [] };
    exported = () => new Response("");
    const { submit, click, user } = setup();
    await submit("Player_1");
    expect(await screen.findByText(/choose All time/)).toBeInTheDocument();
    expect(screen.getByText(/Just requested an analysis/)).toBeInTheDocument();

    await click("Import again");
    await user.click(screen.getByLabelText("All time"));
    await submit();
    expect(await screen.findByText(/no analysed games/)).toBeInTheDocument();
    expect(screen.queryByText(/choose All time/)).not.toBeInTheDocument();
  });

  it("shows the Elo when there was nothing new, and no Elo line without one", async () => {
    imports = {
      last_username: "Player_1",
      external_ids: lichessGames(2).map((game) => game.id),
    };
    const { submit, click, onEnd } = setup();
    await submit("Player_1");
    expect(await screen.findByText("Your Elo is 1540.")).toBeInTheDocument();
    expect(screen.getByText("There are no new games to import.")).toBeInTheDocument();
    expect(posts).toMatchObject([{ games: [], final: true }]);
    expect(onEnd).toHaveBeenCalledWith(
      expect.objectContaining({ uploadAttempted: false }),
    );

    rating = null;
    await click("Import again");
    await submit();
    await screen.findByText("There are no new games to import.");
    expect(screen.queryByText(/Your Elo/)).not.toBeInTheDocument();
  });

  it("says that importing again is needed when the import could not finish", async () => {
    imports = { last_username: "Player_1", external_ids: [] };
    exported = () => new Response(ndjson(lichessGames(10)));
    const answered = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockImplementation(async (input, init) =>
      init?.method === "POST" && JSON.parse(String(init.body)).final
        ? json({}, 503)
        : answered(input, init),
    );
    const { submit } = setup();
    await submit("Player_1");
    expect(
      await screen.findByText(/may be out of date until you import again/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/scores are being updated/)).not.toBeInTheDocument();
  });

  describe("while an upload gets no answer", () => {
    const startHung = async () => {
      imports = { last_username: "Player_1", external_ids: [] };
      let answer: () => void = () => {};
      const answered = vi.mocked(fetch).getMockImplementation()!;
      vi.mocked(fetch).mockImplementation((input, init) =>
        init?.method === "POST"
          ? new Promise((resolve) => {
              answer = () => resolve(answered(input, init));
              posts.push(JSON.parse(String(init.body)));
            })
          : answered(input, init),
      );
      const helpers = setup();
      await helpers.submit("Player_1");
      await waitFor(() => expect(posts).toHaveLength(1));
      return { ...helpers, answer: () => answer() };
    };

    it("closes on a second Escape, but not while the key is held", async () => {
      const { user, onClose } = await startHung();
      await user.keyboard("{Escape}");
      fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape", repeat: true });
      expect(onClose).not.toHaveBeenCalled();
      await user.keyboard("{Escape}");
      expect(onClose).toHaveBeenCalledTimes(1);
    });

    it("closes with Close, and still reports the end", async () => {
      const { user, click, onClose, onEnd, view, answer } = await startHung();
      await user.dblClick(screen.getByRole("button", { name: "Stop" }));
      expect(onClose).not.toHaveBeenCalled();
      await click("Close");
      expect(onClose).toHaveBeenCalledTimes(1);
      view.unmount();
      expect(onEnd).not.toHaveBeenCalled();
      answer();
      await waitFor(() =>
        expect(onEnd).toHaveBeenCalledWith(
          expect.objectContaining({ uploadAttempted: true }),
        ),
      );
    });
  });

  describe("while an import runs", () => {
    /** Starts an import whose export never answers until it is aborted. */
    const startEndless = async () => {
      imports = { last_username: "Player_1", external_ids: [] };
      let signal: AbortSignal | undefined;
      const answered = vi.mocked(fetch).getMockImplementation()!;
      vi.mocked(fetch).mockImplementation((input, init) => {
        if (!String(input).includes("/api/games/user/")) return answered(input, init);
        signal = init!.signal!;
        return new Promise((_, reject) => {
          signal!.addEventListener("abort", () => reject(signal!.reason));
        });
      });
      const helpers = setup();
      await helpers.submit("Player_1");
      await screen.findByRole("button", { name: "Stop" });
      await waitFor(() => expect(signal).toBeDefined());
      return { ...helpers, signal: signal! };
    };

    it("stops instead of closing on Escape, then reports", async () => {
      const { user, onClose, signal, click } = await startEndless();
      await user.keyboard("{Escape}");
      expect(signal.aborted).toBe(true);
      expect(await screen.findByText(/You stopped the import/)).toBeInTheDocument();
      expect(onClose).not.toHaveBeenCalled();
      await click("Done");
      expect(onClose).toHaveBeenCalledTimes(1);
    });

    it("stops when it is removed, as on leaving the page", async () => {
      const { view, onEnd, onAccountChanged, signal } = await startEndless();
      view.unmount();
      expect(signal.aborted).toBe(true);
      await waitFor(() => expect(onEnd).toHaveBeenCalledTimes(1));
      expect(onAccountChanged).not.toHaveBeenCalled();
    });

    it("says so when it is removed because the account changed", async () => {
      const { view, onAccountChanged } = await startEndless();
      signInAs(2);
      view.unmount();
      await waitFor(() => expect(onAccountChanged).toHaveBeenCalledTimes(1));
      expect(posts).toEqual([]);
    });
  });

  it("keeps key presses from the page behind it", async () => {
    const onKey = vi.fn();
    window.addEventListener("keydown", onKey);
    const { user } = setup();
    screen.getByRole("dialog").focus();
    await user.keyboard("{ArrowLeft}");
    window.removeEventListener("keydown", onKey);
    expect(onKey).not.toHaveBeenCalled();
  });
});
