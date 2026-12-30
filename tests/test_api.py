"""Tests for api_server FastAPI app."""
from fastapi.testclient import TestClient
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from api_server import app

client = TestClient(app)


def test_read_root_redirects():
    response = client.get("/")
    assert response.status_code in (200, 307, 308)


def test_status_endpoint():
    response = client.get("/status")
    assert response.status_code == 200
    data = response.json()
    assert "status" in data
    assert "logs" in data


def test_analyze_post():
    # Don't launch a real pipeline from the test suite; release the slot we claim.
    import api_server
    from unittest.mock import patch
    try:
        with patch("api_server.threading.Thread"):
            response = client.post("/analyze", json={})
        assert response.status_code in (200, 400)
    finally:
        api_server.state.owner = None


def test_stop_endpoint():
    response = client.post("/stop")
    assert response.status_code == 200
    assert "status" in response.json()


def test_static_no_cache_headers():
    """Verify static assets receive Cache-Control no-cache headers."""
    response = client.get("/static/index.html")
    assert response.status_code == 200
    cache = response.headers.get("cache-control", "") or response.headers.get("Cache-Control", "")
    assert "no-cache" in cache.lower() or "no-store" in cache.lower()


def test_analyze_with_min_price_and_industries():
    """Verify /analyze builds cmd with --min-price and --industries when provided."""
    from unittest.mock import patch
    with patch("api_server.state") as mock_state:
        mock_state.status = "idle"
        mock_state.process = None
        with patch("api_server.threading.Thread") as mock_thread:
            response = client.post("/analyze", json={
                "min_price": 1.0,
                "industries": ["Technology", "Energy"],
                "skip_scraper": True
            })
            assert response.status_code == 200
            call_kwargs = mock_thread.call_args[1]
            cmd = call_kwargs["args"][0]
    assert any("--min-price=1.0" in arg for arg in cmd)
    ind_arg = [a for a in cmd if a.startswith("--industries=")]
    assert len(ind_arg) == 1
    assert "Technology" in ind_arg[0] and "Energy" in ind_arg[0]


def test_analyze_with_include_exclude_stocks():
    """Verify /analyze builds cmd with --include-stocks and --exclude-stocks when provided."""
    from unittest.mock import patch
    with patch("api_server.state") as mock_state:
        mock_state.status = "idle"
        mock_state.process = None
        with patch("api_server.threading.Thread") as mock_thread:
            response = client.post("/analyze", json={
                "include_stocks": ["AAPL", "MSFT", "GOOGL"],
                "exclude_stocks": ["TSLA"],
                "skip_scraper": True,
            })
            assert response.status_code == 200
            cmd = mock_thread.call_args[1]["args"][0]
    inc = [a for a in cmd if a.startswith("--include-stocks=")]
    exc = [a for a in cmd if a.startswith("--exclude-stocks=")]
    assert len(inc) == 1
    assert len(exc) == 1
    assert "AAPL" in inc[0] and "MSFT" in inc[0] and "GOOGL" in inc[0]
    assert "TSLA" in exc[0]


def test_etf_analyze_post():
    """POST /etf-analyze starts pipeline and returns session_id."""
    from unittest.mock import patch
    with patch("api_server.run_etf_pipeline_background"):
        response = client.post("/etf-analyze", json={
            "max_expense_ratio": 0.005,
            "min_aum": 1e9,
            "min_history_years": 3.0,
            "nyse_nasdaq_only": True,
            "skip_scraper": False,
            "skip_fetcher": False,
        })
    assert response.status_code == 200
    data = response.json()
    assert "session_id" in data
    assert "status" in data


def test_etf_status_404():
    """GET /etf-status/{id} returns 404 for a valid-format but unknown session."""
    response = client.get("/etf-status/deadbeef")
    assert response.status_code == 404


def test_etf_log_404():
    """GET /etf-log/{id} returns 404 for a valid-format but unknown session."""
    response = client.get("/etf-log/deadbeef")
    assert response.status_code == 404


def test_etf_status_invalid_id():
    """GET /etf-status/{id} returns 400 for a malformed session ID."""
    assert client.get("/etf-status/nonexistent-id-99").status_code == 400


def test_etf_log_invalid_id():
    """GET /etf-log/{id} returns 400 for a malformed session ID."""
    assert client.get("/etf-log/nonexistent-id-99").status_code == 400



def test_analyze_stops_running_pipeline_and_starts_new_one():
    """Run Analysis takes over: anything already running is stopped first."""
    import api_server
    from unittest.mock import patch
    with patch("api_server._stop_running_pipelines", return_value=["pipeline"]) as stop_mock, \
         patch("api_server.threading.Thread"):
        r = client.post("/analyze", json={"skip_scraper": True})
    try:
        assert r.status_code == 200
        stop_mock.assert_called_once()
        assert r.json()["stopped_previous"] == ["pipeline"]
        assert "Stopped previous run" in r.json()["message"]
    finally:
        api_server.state.owner = None


def test_smart_portfolio_start_stops_running_pipelines():
    import api_server
    from unittest.mock import patch
    with patch("api_server._stop_running_pipelines", return_value=["pipeline"]) as stop_mock, \
         patch("api_server.threading.Thread"):
        r = client.post("/smart-portfolio", json={})
    try:
        assert r.status_code == 200
        stop_mock.assert_called_once()
        assert r.json()["stopped_previous"] == ["pipeline"]
    finally:
        api_server.state.owner = None


def test_stale_run_cannot_clear_newer_runs_slot():
    import api_server
    old = api_server.state.begin_run("pipeline")
    new = api_server.state.begin_run("pipeline")
    api_server.state.end_run(old)          # old run finishing late
    assert api_server.state.owner is not None and api_server.state.owner[1] == new
    api_server.state.end_run(new)
    assert api_server.state.owner is None


def test_stop_kills_process_tree_and_marks_stopped():
    import api_server
    from unittest.mock import patch, MagicMock
    fake = MagicMock()
    api_server.state.process = fake
    api_server.state.status = "running"
    with patch("api_server._kill_process_tree") as kill:
        r = client.post("/stop")
    assert r.status_code == 200 and r.json()["status"] == "stopped"
    kill.assert_called_once_with(fake)
    assert api_server.state.status == "stopped" and api_server.state.process is None
    api_server.state.status = "idle"
