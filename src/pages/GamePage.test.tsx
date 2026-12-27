import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import GamePage from "./GamePage";

vi.mock("../components/AppNav", () => ({ default: () => null }));
vi.mock("../components/ChessGame", () => ({
  default: ({
    onViewAnalysis,
  }: {
    onViewAnalysis: (sessionId: string | null) => void;
  }) => (
    <>
      <button onClick={() => onViewAnalysis("session-1")}>with session</button>
      <button onClick={() => onViewAnalysis(null)}>without session</button>
    </>
  ),
}));

function LocationProbe() {
  const { pathname, search } = useLocation();
  return <output>{pathname + search}</output>;
}

describe("GamePage view analysis", () => {
  it.each([
    ["with session", "/game?id=session-1"],
    ["without session", "/history"],
  ])("%s navigates to %s", (button, destination) => {
    render(
      <MemoryRouter initialEntries={["/play"]}>
        <GamePage />
        <LocationProbe />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: button }));

    expect(screen.getByRole("status")).toHaveTextContent(destination);
  });
});
