"""Serve the API for the browser suite, with the opening registry already warm.

The app builds its opening graph lazily, on the first request that needs it. A
checkout with no `.opening_graph_cache` pays 10-20s for that, more on a busy
machine, while `/health` already reports ok. The browser suite then spent its
assertion timeouts waiting on the build rather than on the UI
(g-e2e-cold-cache).

This entry point builds the registry BEFORE the server binds its port, so
Playwright's `/health` wait covers it. It warms this process rather than only the
disk cache, so readiness does not depend on the cache being writable or enabled.
A failed build raises here and the server never starts, which Playwright reports
at once.

Production must not do this: its healthcheck window is 30s, so it warms in a
background thread instead (app/opening_prewarm.py).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import uvicorn

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.logging_config import configure_logging  # noqa: E402
from app.opening_roots import get_opening_roots  # noqa: E402


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args(argv)

    # app.main also does this, but uvicorn imports it only after the build. Without
    # it here, a start that runs out Playwright's timeout would log nothing.
    configure_logging()
    get_opening_roots()

    # Keep idle connections alive longer than any gap a run can produce.
    #
    # Playwright's request context pools sockets, so with uvicorn's 5s default the
    # server closes an idle keep-alive connection while the client still holds it.
    # A request issued in the window between that close and the client noticing it
    # dies with ECONNRESET / "socket hang up" before reaching the app — a transport
    # race, reproducible at a ~5.000s idle gap, that failed the pre-push gate on a
    # fixture login. What matters is that 75s is longer than any idle gap in a run,
    # not how it compares with a test's timeout, which some specs raise past it. See g-e2e-login-econnreset.
    #
    # One worker and no reload: either would serve from a child process that does
    # not have the registry built above.
    uvicorn.run(
        "app.main:app",
        host="127.0.0.1",
        port=args.port,
        access_log=False,
        timeout_keep_alive=75,
        workers=1,
        reload=False,
    )


if __name__ == "__main__":
    main()
