import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { useTabReturn } from "./useTabReturn";

const setVisibility = (state: DocumentVisibilityState) => {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    value: state,
  });
  document.dispatchEvent(new Event("visibilitychange"));
};
const focus = () => window.dispatchEvent(new Event("focus"));

describe("useTabReturn", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => {
    vi.useRealTimers();
    Reflect.deleteProperty(document, "visibilityState");
  });

  it("counts focus and visibilitychange within 2 s as one return", () => {
    const callback = vi.fn();
    renderHook(() => useTabReturn(callback));

    setVisibility("visible");
    vi.advanceTimersByTime(1900);
    focus();
    expect(callback).toHaveBeenCalledTimes(1);

    vi.advanceTimersByTime(200);
    focus();
    expect(callback).toHaveBeenCalledTimes(2);
  });

  it("ignores the tab being hidden", () => {
    const callback = vi.fn();
    renderHook(() => useTabReturn(callback));

    setVisibility("hidden");
    expect(callback).not.toHaveBeenCalled();

    setVisibility("visible");
    expect(callback).toHaveBeenCalledTimes(1);
  });

  it("calls the latest callback, and none after unmount", () => {
    const first = vi.fn();
    const second = vi.fn();
    const { rerender, unmount } = renderHook(({ cb }) => useTabReturn(cb), {
      initialProps: { cb: first },
    });
    rerender({ cb: second });
    focus();
    expect(first).not.toHaveBeenCalled();
    expect(second).toHaveBeenCalledTimes(1);

    unmount();
    vi.advanceTimersByTime(3000);
    focus();
    expect(second).toHaveBeenCalledTimes(1);
  });
});
