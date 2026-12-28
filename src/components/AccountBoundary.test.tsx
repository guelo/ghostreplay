import { useEffect } from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { User } from "../contexts/authContextShared";
import { render, screen } from "../test/utils";
import AccountBoundary from "./AccountBoundary";

const auth = vi.hoisted(() => ({
  current: { user: null as User | null, isLoading: false },
}));
vi.mock("../contexts/useAuth", () => ({ useAuth: () => auth.current }));

const request = vi.fn();
function Page() {
  useEffect(() => {
    request();
  }, []);
  return <p>the page</p>;
}

const ui = () => (
  <MemoryRouter>
    <AccountBoundary loading={<p>loading text</p>}>
      <Page />
    </AccountBoundary>
  </MemoryRouter>
);
const ghost: User = { id: 1, username: "ghost_1", isAnonymous: true };

describe("AccountBoundary", () => {
  beforeEach(() => {
    request.mockClear();
    auth.current = { user: ghost, isLoading: false };
  });

  it("remounts the children for a new user, but not for a claim", () => {
    const { rerender } = render(ui());
    expect(request).toHaveBeenCalledTimes(1);

    auth.current = {
      user: { id: 1, username: "claimed", isAnonymous: false },
      isLoading: false,
    };
    rerender(ui());
    expect(request).toHaveBeenCalledTimes(1);

    auth.current = { user: { ...ghost, id: 2 }, isLoading: false };
    rerender(ui());
    expect(request).toHaveBeenCalledTimes(2);
  });

  it("keeps the children while a signed-in user is claiming", () => {
    const { rerender } = render(ui());
    auth.current = { user: ghost, isLoading: true };
    rerender(ui());

    expect(screen.getByText("the page")).toBeInTheDocument();
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("requests nothing without a user, neither while loading nor signed out", () => {
    auth.current = { user: null, isLoading: true };
    const { rerender } = render(ui());
    expect(screen.getByText("loading text")).toBeInTheDocument();

    auth.current = { user: null, isLoading: false };
    rerender(ui());
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Log in" })).toHaveAttribute(
      "href",
      "/login",
    );
    expect(request).not.toHaveBeenCalled();
  });
});
