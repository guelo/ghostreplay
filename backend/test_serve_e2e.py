"""The browser suite's server must not accept requests before openings are warm.

No test here runs the real build or binds a port (g-e2e-cold-cache).
"""

import pytest

from scripts import serve_e2e


@pytest.fixture(autouse=True)
def _keep_test_logging(monkeypatch):
    monkeypatch.setattr(serve_e2e, "configure_logging", lambda: None)


def test_registry_is_warm_before_the_server_starts(monkeypatch):
    calls = []
    monkeypatch.setattr(serve_e2e, "get_opening_roots", lambda: calls.append("warm"))
    monkeypatch.setattr(
        serve_e2e.uvicorn, "run", lambda *a, **kw: calls.append(("serve", kw["port"]))
    )

    serve_e2e.main(["--port", "8399"])

    assert calls == ["warm", ("serve", 8399)]


def test_failed_build_never_reports_ready(monkeypatch):
    def fail():
        raise RuntimeError("graph build exploded")

    served = []
    monkeypatch.setattr(serve_e2e, "get_opening_roots", fail)
    monkeypatch.setattr(serve_e2e.uvicorn, "run", lambda *a, **kw: served.append(kw))

    with pytest.raises(RuntimeError, match="graph build exploded"):
        serve_e2e.main(["--port", "8399"])

    assert served == []


def test_build_progress_is_logged(monkeypatch):
    # The build runs before app.main is imported, so nothing else has set up
    # logging yet; a start that times out must still say what it was doing.
    configured = []
    monkeypatch.setattr(serve_e2e, "configure_logging", lambda: configured.append(True))
    seen = []
    monkeypatch.setattr(serve_e2e, "get_opening_roots", lambda: seen.extend(configured))
    monkeypatch.setattr(serve_e2e.uvicorn, "run", lambda *a, **kw: None)

    serve_e2e.main(["--port", "8399"])

    assert seen == [True]
