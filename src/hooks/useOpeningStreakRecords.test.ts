import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { useOpeningStreakRecords } from "./useOpeningStreakRecords";
import type {
  OpeningPlayerColor,
  OpeningStreakRecordsResponse,
} from "../utils/api";

const fetchMock = vi.fn();

vi.mock("../utils/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../utils/api")>()),
  fetchOpeningStreakRecords: (...args: unknown[]) => fetchMock(...args),
}));

type Request = {
  color: OpeningPlayerColor;
  signal: AbortSignal;
  resolve: (records: Record<string, number>) => Promise<void>;
  reject: () => Promise<void>;
};
let requests: Request[] = [];

beforeEach(() => {
  requests = [];
  fetchMock.mockReset();
  fetchMock.mockImplementation(
    (color: OpeningPlayerColor, { signal }: { signal: AbortSignal }) =>
      new Promise<OpeningStreakRecordsResponse>((resolve, reject) => {
        requests.push({
          color,
          signal,
          resolve: (records) =>
            act(async () => resolve({ player_color: color, records })),
          reject: () => act(async () => reject(new Error("offline"))),
        });
      }),
  );
});

const setup = (color: OpeningPlayerColor | null, key = "a") =>
  renderHook(
    (props: { color: OpeningPlayerColor | null; key: string }) =>
      useOpeningStreakRecords(props.color, props.key),
    { initialProps: { color, key } },
  );

describe("useOpeningStreakRecords", () => {
  it("returns null until the records load", async () => {
    const { result } = setup("white");
    expect(result.current).toBeNull();

    await requests[0].resolve({ k1: 4, k2: 0 });

    expect(requests[0].color).toBe("white");
    expect(result.current).toEqual(new Map([["k1", 4], ["k2", 0]]));
  });

  it("fetches nothing without a colour", () => {
    const { result } = setup(null);
    expect(result.current).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    ["refresh key", { color: "white" as const, key: "b" }],
    ["colour", { color: "black" as const, key: "a" }],
  ])("hides the old records as soon as the %s changes", async (_name, next) => {
    const { result, rerender } = setup("white");
    await requests[0].resolve({ k1: 4 });

    rerender(next);
    expect(result.current).toBeNull();

    await requests[1].resolve({ k1: 6 });
    expect(result.current?.get("k1")).toBe(6);
  });

  it("ignores a response that arrives after the key changed", async () => {
    const { result, rerender } = setup("white");
    rerender({ color: "white", key: "b" });
    expect(requests[0].signal.aborted).toBe(true);

    await requests[1].resolve({ k1: 6 });
    await requests[0].resolve({ k1: 4 });

    expect(result.current?.get("k1")).toBe(6);
  });

  it("stays null when the fetch for the current key fails", async () => {
    const { result, rerender } = setup("white");
    await requests[0].resolve({ k1: 4 });
    rerender({ color: "white", key: "b" });

    await requests[1].reject();

    expect(result.current).toBeNull();
  });
});
