import { useContext } from "react";
import { AuthContext } from "../contexts/authContextShared";
import {
  ownsDrillReview,
  useDrillReviewStore,
  type DrillReview,
} from "../stores/drillReviewStore";

/** What is kept on screen for this drill, or null when it belongs to another one. */
export const useDrillReview = (sessionId: string | null): DrillReview | null => {
  // Signing out changes the owner but not the record, so render again when it happens.
  useContext(AuthContext);
  const review = useDrillReviewStore((s) => s.review);
  return ownsDrillReview(review, sessionId) ? review : null;
};
