import { Fragment, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { useAuth } from "../contexts/useAuth";
import "./AccountBoundary.css";

type AccountBoundaryProps = {
  /** Shown while it is not yet known who is signed in. */
  loading: ReactNode;
  children: ReactNode;
};

/**
 * Ties `children` to one account: they mount only once a user is known, and a
 * change of user remounts them, which drops their state and any response still
 * on its way. Claiming an anonymous account keeps the user id, so it does not.
 */
function AccountBoundary({ loading, children }: AccountBoundaryProps) {
  const { user, isLoading } = useAuth();

  if (user) return <Fragment key={user.id}>{children}</Fragment>;
  if (isLoading) return loading;

  return (
    <div className="account-boundary">
      <p className="account-boundary__title">You're signed out.</p>
      <div className="account-boundary__actions">
        {/* A page load signs in again, or creates an anonymous account. */}
        <button
          type="button"
          className="chess-button primary"
          onClick={() => window.location.reload()}
        >
          Try again
        </button>
        <Link to="/login">Log in</Link>
      </div>
    </div>
  );
}

export default AccountBoundary;
