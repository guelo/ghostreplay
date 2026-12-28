import { useEffect, useRef } from "react";

/** Focus and visibilitychange usually arrive together and count as one return. */
const SAME_RETURN_MS = 2000;

/** Calls back when the user returns to this tab or window. */
export function useTabReturn(callback: () => void): void {
  const callbackRef = useRef(callback);
  useEffect(() => {
    callbackRef.current = callback;
  }, [callback]);

  useEffect(() => {
    let lastReturn = -Infinity;
    const handleReturn = () => {
      if (document.visibilityState !== "visible") return;
      const now = performance.now();
      if (now - lastReturn < SAME_RETURN_MS) return;
      lastReturn = now;
      callbackRef.current();
    };
    window.addEventListener("focus", handleReturn);
    document.addEventListener("visibilitychange", handleReturn);
    return () => {
      window.removeEventListener("focus", handleReturn);
      document.removeEventListener("visibilitychange", handleReturn);
    };
  }, []);
}
