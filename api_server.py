import re
import sys

# Force UTF-8 stdout/stderr so Unicode in AI responses doesn't crash on Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Load .env from the project root before anything else reads os.environ
try:
    import os as _os
    from dotenv import load_dotenv
    load_dotenv(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), ".env"), override=True)
except ImportError:
    pass

from fastapi import Depends, FastAPI, HTTPException, Security
from fastapi.responses import FileResponse
from fastapi.security import APIKeyHeader
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
import subprocess
import os
from typing import Optional, List, Dict
import sys
import threading
import time

import config  # must be top-level so config.ETF_SESSIONS_DIR is available in all endpoints

app = FastAPI(title="Stock Analysis API", description="API to trigger stock analysis pipeline with custom filters.")

# ── Auth ──────────────────────────────────────────────────────────────────────
# Set the SECRET_API_KEY environment variable to require authentication on all
# pipeline endpoints.  If the variable is unset the server runs in open mode
# (convenient for local dev).  When set, callers must pass the key as either:
#   • HTTP header:  X-API-Key: <key>
#   • Query param:  ?api_key=<key>   (fallback for tools that can't set headers)
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

def _require_api_key(key: Optional[str] = Security(_api_key_header)) -> None:
    expected = os.environ.get("SECRET_API_KEY")
    if expected and key != expected:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")

# ── Session ID validation ─────────────────────────────────────────────────────
_SESSION_ID_RE = re.compile(r"^[a-f0-9]{8}$")

def _validate_session_id(session_id: str, label: str = "session") -> None:
    """Reject session IDs that could be used for path traversal."""
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise HTTPException(status_code=400, detail=f"Invalid {label} ID format")


@app.middleware("http")
async def add_no_cache_static(request, call_next):
    """Prevent caching of static assets so users always get the latest UI."""
    response = await call_next(request)
    if request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


app.mount("/static", StaticFiles(directory="static"), name="static")

# Global State
class PipelineState:
    def __init__(self):
        self.process: Optional[subprocess.Popen] = None
        self.logs: List[str] = []
        self.status: str = "idle"  # idle, running, completed, error, stopped
        self.return_code: Optional[int] = None
        self._lock = threading.Lock()
        self.owner: Optional[tuple] = None   # (label, token) of the active run
        self._token_seq = 0
        self.thread: Optional[threading.Thread] = None

    def append_log(self, line: str) -> None:
        with self._lock:
            self.logs.append(line)

    def reset_logs(self) -> None:
        with self._lock:
            self.logs = []

    def get_logs_str(self) -> str:
        with self._lock:
            return "".join(self.logs)

    # ── Single-run slot ──────────────────────────────────────────────────────
    # The stock pipeline (scrape -> rank -> optimize) writes shared files
    # (DB, top_50_stocks.csv, optimal_portfolio.csv), so only one run may be
    # active at a time, whether started from the Pipeline tab or Smart Portfolio.
    # Starting a new run STOPS the old one (see _stop_running_pipelines); each run
    # holds a unique token so a dying old run can never clear a newer run's slot.
    def begin_run(self, label: str) -> int:
        with self._lock:
            self._token_seq += 1
            self.owner = (label, self._token_seq)
            return self._token_seq

    def end_run(self, token: int) -> None:
        with self._lock:
            if self.owner and self.owner[1] == token:
                self.owner = None

state = PipelineState()


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Kill a subprocess AND all its children (pipeline scripts spawn their own)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=15)
        else:
            import signal
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
    finally:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _stop_running_pipelines() -> List[str]:
    """Stop every active stock-pipeline run: the Pipeline-tab run (killing its whole
    process tree) and any Smart Portfolio run (kill its pipeline subprocess and flag
    it so its later phases cancel). Returns labels of what was stopped."""
    stopped: List[str] = []

    proc = state.process
    if proc:
        state.append_log("\n[API] Stopping running pipeline (process tree)...\n")
        state.status = "stopped"  # set first so the run thread doesn't overwrite it with "error"
        try:
            _kill_process_tree(proc)
        except Exception as e:
            state.append_log(f"\n[API] Error stopping process: {e}\n")
        state.process = None
        stopped.append("pipeline")

    for sess in smart_portfolio_sessions.values():
        if sess.get("status") == "running":
            sess["_stopped"] = True
            sp = sess.get("_proc")
            if sp is not None:
                try:
                    _kill_process_tree(sp)
                except Exception:
                    pass
            stopped.append("smart-portfolio")

    # Let the old Pipeline-tab thread finish unwinding before a new run starts,
    # otherwise it could clobber the new run's state.process / status.
    t = state.thread
    if t is not None and t.is_alive() and t is not threading.current_thread():
        t.join(timeout=15)
    return stopped


def _cleanup_old_sessions(sessions: Dict[str, Dict], max_age_hours: int = 24) -> None:
    """Evict sessions older than max_age_hours to prevent unbounded memory growth."""
    cutoff = time.time() - max_age_hours * 3600
    stale = [k for k, v in sessions.items() if v.get("_created", 0) < cutoff]
    for k in stale:
        del sessions[k]

@app.get("/")
async def read_root():
    return RedirectResponse(url="/static/index.html")

class HoldingItem(BaseModel):
    symbol: str
    amount: float

class PortfolioCompareRequest(BaseModel):
    holdings: List[HoldingItem]
    start_date: str
    end_date: str

class AnalyzeRequest(BaseModel):
    min_history: float = 5.0
    max_ipo: float = 10.0
    min_market_cap: Optional[float] = None
    max_pe_by_sector: Optional[Dict[str, float]] = None  # e.g. {"Technology": 30, "Healthcare": 25}
    min_price: Optional[float] = None
    no_exchange_filter: bool = False
    industries: Optional[List[str]] = None
    include_stocks: Optional[List[str]] = None  # Only consider these in the optimized portfolio
    exclude_stocks: Optional[List[str]] = None  # Exclude these from the optimized portfolio
    max_pages: int = 200
    skip_scraper: bool = False


class ETFAnalyzeRequest(BaseModel):
    max_expense_ratio: float = 0.005
    min_aum: float = 1e9
    min_history_years: float = 3.0
    nyse_nasdaq_only: bool = True
    skip_scraper: bool = False
    skip_fetcher: bool = False
    max_pages: int = 40  # number of scraper pages (~100 ETFs each)


class MFAnalyzeRequest(BaseModel):
    max_expense_ratio: float = 0.015   # 1.5 % as decimal
    min_aum: float = 1e9
    min_history_years: float = 5.0
    categories: Optional[List[str]] = None   # e.g. ["Equity", "Bond"]
    skip_scraper: bool = False
    skip_fetcher: bool = False
    max_pages: int = 80  # number of scraper pages (~100 MFs each)


etf_sessions: Dict[str, Dict] = {}
mf_sessions:  Dict[str, Dict] = {}


def run_etf_pipeline_background(session_id: str, req: ETFAnalyzeRequest):
    _cleanup_old_sessions(etf_sessions)
    etf_sessions[session_id] = {"status": "running", "logs": [], "report_path": None, "_created": time.time()}
    cwd = os.path.dirname(os.path.abspath(__file__))
    session_dir = os.path.join(config.ETF_SESSIONS_DIR, session_id)
    os.makedirs(session_dir, exist_ok=True)
    log_file_path = os.path.join(session_dir, "pipeline.log")
    cmd = [sys.executable, "-u", "run_etf_pipeline.py", f"--session-id={session_id}",
           f"--max-expense-ratio={req.max_expense_ratio*100}", f"--min-aum={req.min_aum}",
           f"--min-history-years={req.min_history_years}", f"--max-pages={req.max_pages}"]
    if not req.nyse_nasdaq_only:
        cmd.append("--no-nyse-nasdaq")
    if req.skip_scraper:
        cmd.append("--skip-scraper")
    if req.skip_fetcher:
        cmd.append("--skip-fetcher")
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"

    def run():
        try:
            with open(log_file_path, "w", encoding="utf-8") as log_file:
                log_file.write(f"--- ETF Pipeline started {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
                log_file.write(f"Command: {' '.join(cmd)}\n\n")
                log_file.flush()
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, cwd=cwd, bufsize=1, env=env,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
                for line in iter(p.stdout.readline, ""):
                    if line:
                        etf_sessions[session_id]["logs"].append(line)
                        log_file.write(line)
                        log_file.flush()
                p.stdout.close()
                rc = p.wait()
                etf_sessions[session_id]["status"] = "completed" if rc == 0 else "error"
                etf_sessions[session_id]["report_path"] = os.path.join(config.ETF_SESSIONS_DIR, session_id, "ETF_REPORT.md")
                log_file.write(f"\n--- Exit code: {rc} ---\n")
        except Exception as e:
            etf_sessions[session_id]["status"] = "error"
            err_msg = f"\n[API] Error: {str(e)}\n"
            etf_sessions[session_id]["logs"].append(err_msg)
            try:
                with open(log_file_path, "a", encoding="utf-8") as log_file:
                    log_file.write(err_msg)
            except Exception:
                pass

    threading.Thread(target=run).start()


def run_pipeline_background(cmd, cwd, run_token=None):
    """
    Runs the pipeline in background, captures output, and updates state.
    """
    global state
    state.status = "running"
    state.reset_logs()
    state.return_code = None
    
    log_file_path = os.path.join(cwd, "pipeline.log")
    
    try:
        # Cleanup old report
        report_path = os.path.join(cwd, "FINAL_REPORT.md")
        if os.path.exists(report_path):
            try: os.remove(report_path)
            except: pass

        # Open log file
        with open(log_file_path, "w") as log_file:
            log_file.write(f"--- Pipeline Started at {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
            log_file.flush()
            
            # Start Process with pipes for stdout/stderr
            # bufsize=1 = line buffered; PYTHONUNBUFFERED for child processes
            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            p = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                cwd=cwd,
                bufsize=1,
                env=env,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0,
                start_new_session=(os.name != 'nt'),
            )
            state.process = p
            
            # Read logs line by line
            for line in iter(p.stdout.readline, ''):
                if line:
                    state.append_log(line)
                    log_file.write(line)
                    log_file.flush()

            p.stdout.close()
            return_code = p.wait()
            state.return_code = return_code
            state.process = None

            # Don't overwrite "stopped" when the user killed the run via /stop
            if return_code == 0:
                if state.status != "stopped":
                    state.status = "completed"
                msg = "\n[API] Pipeline finished successfully.\n"
                state.append_log(msg)
                log_file.write(msg)
            else:
                if state.status != "stopped":
                    state.status = "error"
                msg = f"\n[API] Pipeline finished with exit code {return_code}.\n"
                state.append_log(msg)
                log_file.write(msg)

    except Exception as e:
        state.status = "error"
        msg = f"\n[API] Error launching process: {str(e)}\n"
        state.append_log(msg)
        try:
            with open(log_file_path, "a") as lf:
                lf.write(msg)
        except: pass
        state.process = None
    finally:
        if run_token is not None:
            state.end_run(run_token)

@app.post("/analyze")
async def run_analysis(req: AnalyzeRequest, _: None = Depends(_require_api_key)):
    """
    Triggers the full analysis pipeline in BACKGROUND.
    Returns immediate success if started.
    """
    global state

    # Starting a new run takes over: stop anything already running first
    # (Pipeline tab or Smart Portfolio), then start fresh.
    stopped = _stop_running_pipelines()
    run_token = state.begin_run("pipeline")

    # Construct command
    cmd = [sys.executable, "-u", "run_pipeline.py"]

    cmd.append(f"--min-history={req.min_history}")
    cmd.append(f"--min-ipo={req.min_history}")
    cmd.append(f"--max-ipo={req.max_ipo}")
    cmd.append(f"--max-pages={req.max_pages}")
    
    if req.max_pe_by_sector:
        import json
        cmd.append(f"--max-pe-by-sector={json.dumps(req.max_pe_by_sector)}")

    if req.min_market_cap is not None:
        cmd.append(f"--min-market-cap={req.min_market_cap}")
    if req.min_price is not None:
        cmd.append(f"--min-price={req.min_price}")
    if req.no_exchange_filter:
        cmd.append("--no-exchange-filter")
    industries = req.industries if req.industries is not None else []
    industries_str = ",".join(str(s).strip() for s in industries if s) if isinstance(industries, list) else ""
    if isinstance(industries, list) and len(industries) > 0 and industries_str:
        cmd.append(f"--industries={industries_str}")
    include_str = ",".join(str(s).strip().upper() for s in (req.include_stocks or []) if s and str(s).strip())
    if include_str:
        cmd.append(f"--include-stocks={include_str}")
    exclude_str = ",".join(str(s).strip().upper() for s in (req.exclude_stocks or []) if s and str(s).strip())
    if exclude_str:
        cmd.append(f"--exclude-stocks={exclude_str}")

    if req.skip_scraper:
        cmd.append("--skip-scraper")

    cwd = os.path.dirname(os.path.abspath(__file__))
    
    # Start Thread
    t = threading.Thread(target=run_pipeline_background, args=(cmd, cwd, run_token))
    state.thread = t
    t.start()
    
    msg = "Pipeline started in background."
    if stopped:
        msg = f"Stopped previous run ({', '.join(stopped)}). " + msg
    return {"status": "started", "message": msg, "stopped_previous": stopped}

@app.post("/portfolio-compare")
async def portfolio_compare(req: PortfolioCompareRequest, _: None = Depends(_require_api_key)):
    """
    Compare a custom portfolio against S&P 500 (SPY) for a given date range.
    Returns metrics (return, volatility, sharpe, alpha, beta) and time series for charting.
    """
    try:
        import portfolio_compare as pc
        holdings = [{"symbol": h.symbol, "amount": h.amount} for h in req.holdings]
        result = pc.run_portfolio_compare(holdings, req.start_date, req.end_date)
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Analysis failed: {str(e)}")

@app.get("/status")
def get_status(_: None = Depends(_require_api_key)):
    """
    Returns current status and full logs.
    """
    global state
    
    # Check if report exists if completed
    report_content = None
    if state.status == "completed":
        cwd = os.path.dirname(os.path.abspath(__file__))
        report_path = os.path.join(cwd, "FINAL_REPORT.md")
        if os.path.exists(report_path):
            with open(report_path, "r") as f:
                report_content = f.read()
    
    return {
        "status": state.status,
        "logs": state.get_logs_str(),
        "report": report_content
    }

def run_mf_pipeline_background(session_id: str, req: MFAnalyzeRequest):
    _cleanup_old_sessions(mf_sessions)
    mf_sessions[session_id] = {"status": "running", "logs": [], "report_path": None, "_created": time.time()}
    cwd = os.path.dirname(os.path.abspath(__file__))
    session_dir = os.path.join(config.MF_SESSIONS_DIR, session_id)
    os.makedirs(session_dir, exist_ok=True)
    log_file_path = os.path.join(session_dir, "pipeline.log")
    cmd = [
        sys.executable, "-u", "run_mf_pipeline.py",
        f"--session-id={session_id}",
        f"--max-expense-ratio={req.max_expense_ratio * 100}",
        f"--min-aum={req.min_aum}",
        f"--min-history-years={req.min_history_years}",
        f"--max-pages={req.max_pages}",
    ]
    if req.categories:
        cmd.append(f"--categories={','.join(req.categories)}")
    if req.skip_scraper:
        cmd.append("--skip-scraper")
    if req.skip_fetcher:
        cmd.append("--skip-fetcher")
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"

    def run():
        try:
            with open(log_file_path, "w", encoding="utf-8") as log_file:
                log_file.write(f"--- MF Pipeline started {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
                log_file.write(f"Command: {' '.join(cmd)}\n\n")
                log_file.flush()
                p = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, cwd=cwd, bufsize=1, env=env,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                )
                for line in iter(p.stdout.readline, ""):
                    if line:
                        mf_sessions[session_id]["logs"].append(line)
                        log_file.write(line)
                        log_file.flush()
                p.stdout.close()
                rc = p.wait()
                mf_sessions[session_id]["status"] = "completed" if rc == 0 else "error"
                mf_sessions[session_id]["report_path"] = os.path.join(
                    config.MF_SESSIONS_DIR, session_id, "MF_REPORT.md"
                )
                log_file.write(f"\n--- Exit code: {rc} ---\n")
        except Exception as e:
            mf_sessions[session_id]["status"] = "error"
            err_msg = f"\n[API] Error: {str(e)}\n"
            mf_sessions[session_id]["logs"].append(err_msg)
            try:
                with open(log_file_path, "a", encoding="utf-8") as lf:
                    lf.write(err_msg)
            except Exception:
                pass

    threading.Thread(target=run).start()


@app.post("/etf-analyze")
async def run_etf_analysis(req: ETFAnalyzeRequest, _: None = Depends(_require_api_key)):
    import uuid
    session_id = str(uuid.uuid4())[:8]
    run_etf_pipeline_background(session_id, req)
    return {"status": "started", "session_id": session_id}


@app.get("/etf-status/{session_id}")
def get_etf_status(session_id: str, _: None = Depends(_require_api_key)):
    _validate_session_id(session_id, "ETF session")
    if session_id not in etf_sessions:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    s = etf_sessions[session_id]
    report_content = None
    if s["status"] == "completed" and s.get("report_path") and os.path.exists(s["report_path"]):
        with open(s["report_path"], "r") as f:
            report_content = f.read()
    log_path = os.path.join(config.ETF_SESSIONS_DIR, session_id, "pipeline.log")
    return {"status": s["status"], "logs": "".join(s["logs"]), "report": report_content, "log_file": log_path}


@app.get("/etf-log/{session_id}")
def get_etf_log(session_id: str, _: None = Depends(_require_api_key)):
    """Return pipeline.log content for a session (for investigation)."""
    _validate_session_id(session_id, "ETF session")
    log_path = os.path.join(config.ETF_SESSIONS_DIR, session_id, "pipeline.log")
    if not os.path.exists(log_path):
        raise HTTPException(status_code=404, detail=f"Log not found for session {session_id}")
    with open(log_path, "r", encoding="utf-8") as f:
        return {"session_id": session_id, "log": f.read()}


# ── Mutual Fund endpoints ─────────────────────────────────────────────────────

@app.post("/mf-analyze")
async def run_mf_analysis(req: MFAnalyzeRequest, _: None = Depends(_require_api_key)):
    import uuid
    session_id = str(uuid.uuid4())[:8]
    run_mf_pipeline_background(session_id, req)
    return {"status": "started", "session_id": session_id}


@app.get("/mf-status/{session_id}")
def get_mf_status(session_id: str, _: None = Depends(_require_api_key)):
    _validate_session_id(session_id, "MF session")
    if session_id not in mf_sessions:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    s = mf_sessions[session_id]
    report_content = None
    if s["status"] == "completed" and s.get("report_path") and os.path.exists(s["report_path"]):
        with open(s["report_path"], "r", encoding="utf-8") as f:
            report_content = f.read()
    log_path = os.path.join(config.MF_SESSIONS_DIR, session_id, "pipeline.log")
    return {
        "status": s["status"],
        "logs": "".join(s["logs"]),
        "report": report_content,
        "log_file": log_path,
    }


@app.get("/mf-log/{session_id}")
def get_mf_log(session_id: str, _: None = Depends(_require_api_key)):
    """Return pipeline.log content for a MF session."""
    _validate_session_id(session_id, "MF session")
    log_path = os.path.join(config.MF_SESSIONS_DIR, session_id, "pipeline.log")
    if not os.path.exists(log_path):
        raise HTTPException(status_code=404, detail=f"Log not found for session {session_id}")
    with open(log_path, "r", encoding="utf-8") as f:
        return {"session_id": session_id, "log": f.read()}


# ── SEC Filings Download ──────────────────────────────────────────────────────

class SecDownloadState:
    def __init__(self):
        self.status: str = "idle"   # idle | running | completed | error
        self.logs:   list[str] = []
        self.results: list[dict] = []
        self._lock = threading.Lock()

    def append_log(self, line: str) -> None:
        with self._lock:
            self.logs.append(line)

    def get_logs_str(self) -> str:
        with self._lock:
            return "".join(self.logs)

    def reset(self) -> None:
        with self._lock:
            self.logs = []
            self.results = []
            self.status = "running"


sec_state = SecDownloadState()


def _run_sec_download_background(portfolio_path: Optional[str], output_dir: Optional[str]) -> None:
    """Background worker: runs the SEC filings downloader and updates sec_state."""
    from deep_analysis.sec_downloader import run_downloader

    def _log(line: str):
        sec_state.append_log(line)

    try:
        results = run_downloader(
            portfolio_path=portfolio_path,
            output_dir=output_dir,
            log_callback=_log,
        )
        with sec_state._lock:
            sec_state.results = results
            sec_state.status = "completed"
    except Exception as exc:
        sec_state.append_log(f"\n[API] Unexpected error: {exc}\n")
        with sec_state._lock:
            sec_state.status = "error"


class SecDownloadRequest(BaseModel):
    portfolio_path: Optional[str] = None  # override; default = portfolio_optimizer/optimal_portfolio.csv
    output_dir: Optional[str] = None      # override; default = config.SEC_FILINGS_DIR


@app.post("/sec-download")
async def start_sec_download(req: SecDownloadRequest = SecDownloadRequest(), _: None = Depends(_require_api_key)):
    """Start a background download of 10-K and 10-Q filings for all portfolio stocks."""
    if sec_state.status == "running":
        raise HTTPException(status_code=400, detail="SEC download already in progress.")
    sec_state.reset()
    threading.Thread(
        target=_run_sec_download_background,
        args=(req.portfolio_path, req.output_dir),
        daemon=True,
    ).start()
    return {"status": "started", "message": "SEC filings download started in background."}


@app.get("/sec-download-status")
def get_sec_download_status(_: None = Depends(_require_api_key)):
    """Return current status, streaming logs, and results of the SEC download job."""
    return {
        "status":  sec_state.status,
        "logs":    sec_state.get_logs_str(),
        "results": sec_state.results,
        "output_dir": config.SEC_FILINGS_DIR,
    }


# ── Deep Portfolio Analysis ───────────────────────────────────────────────────

class DeepAnalysisState:
    def __init__(self):
        self.status: str = "idle"   # idle | running | completed | error
        self.logs:   list[str] = []
        self.results: list[dict] = []
        self._lock = threading.Lock()

    def append_log(self, line: str) -> None:
        with self._lock:
            self.logs.append(line)

    def get_logs_str(self) -> str:
        with self._lock:
            return "".join(self.logs)

    def reset(self) -> None:
        with self._lock:
            self.logs = []
            self.results = []
            self.status = "running"


deep_analysis_state = DeepAnalysisState()


def _run_deep_analysis_background(
    portfolio_path: Optional[str],
    sec_filings_dir: Optional[str],
    reports_dir: Optional[str],
    symbols: Optional[list],
) -> None:
    """Background worker: runs the deep portfolio analysis and updates deep_analysis_state."""
    import tempfile
    import pandas as pd
    from deep_analysis.main import run_deep_analysis

    def _log(line: str):
        deep_analysis_state.append_log(line)

    _tmp_path = None
    try:
        # When a custom symbol list is provided, the SEC downloader must know
        # about those tickers (it reads from a portfolio CSV, not a symbols list).
        # Write a temp CSV so the downloader fetches filings for the right stocks.
        effective_portfolio_path = portfolio_path
        if symbols and not portfolio_path:
            tmp = tempfile.NamedTemporaryFile(
                mode="w", suffix=".csv", delete=False, encoding="utf-8"
            )
            pd.DataFrame({"Symbol": [s.upper() for s in symbols]}).to_csv(tmp.name, index=False)
            tmp.close()
            _tmp_path = tmp.name
            effective_portfolio_path = _tmp_path
            _log(f"[API] Custom symbol list: {', '.join(s.upper() for s in symbols)}\n")

        results = run_deep_analysis(
            portfolio_path=effective_portfolio_path,
            sec_filings_dir=sec_filings_dir,
            reports_dir=reports_dir,
            symbols=symbols,
            log_callback=_log,
        )
        with deep_analysis_state._lock:
            deep_analysis_state.results = results
            deep_analysis_state.status = "completed"
    except Exception as exc:
        deep_analysis_state.append_log(f"\n[API] Unexpected error: {exc}\n")
        with deep_analysis_state._lock:
            deep_analysis_state.status = "error"
    finally:
        if _tmp_path and os.path.exists(_tmp_path):
            try:
                os.unlink(_tmp_path)
            except Exception:
                pass


class DeepAnalysisRequest(BaseModel):
    portfolio_path: Optional[str] = None
    symbols: Optional[list] = None   # if None, analyse all portfolio stocks
    reports_dir: Optional[str] = None


@app.post("/deep-analysis")
async def start_deep_analysis(
    req: DeepAnalysisRequest = DeepAnalysisRequest(),
    _: None = Depends(_require_api_key),
):
    """Start a background deep AI analysis for all (or specified) portfolio stocks."""
    if deep_analysis_state.status == "running":
        raise HTTPException(status_code=400, detail="Deep analysis already in progress.")
    deep_analysis_state.reset()
    threading.Thread(
        target=_run_deep_analysis_background,
        args=(req.portfolio_path, config.SEC_FILINGS_DIR, req.reports_dir, req.symbols),
        daemon=True,
    ).start()
    return {"status": "started", "message": "Deep portfolio analysis started in background."}


@app.get("/deep-analysis-status")
def get_deep_analysis_status(_: None = Depends(_require_api_key)):
    """Return current status, streaming logs, and results of the deep analysis job."""
    return {
        "status":      deep_analysis_state.status,
        "logs":        deep_analysis_state.get_logs_str(),
        "results":     deep_analysis_state.results,
        "reports_dir": config.DEEP_ANALYSIS_DIR,
    }


@app.get("/deep-analysis-report/{symbol}")
def get_deep_analysis_report(symbol: str):
    """Serve the latest HTML deep-analysis report for a given stock symbol."""
    import glob as _glob
    sym = symbol.upper()
    pattern = os.path.join(config.DEEP_ANALYSIS_DIR, f"{sym}_deep_analysis_*.html")
    matches = sorted(_glob.glob(pattern), reverse=True)
    if not matches:
        raise HTTPException(status_code=404, detail=f"No report found for {sym}")
    return FileResponse(matches[0], media_type="text/html")


@app.post("/deep-analysis-regenerate-html")
def regenerate_html_reports_endpoint(_: None = Depends(_require_api_key)):
    """Re-render all existing .md reports to HTML using the current template."""
    from deep_analysis.report_writer import regenerate_html_reports
    count = regenerate_html_reports(config.DEEP_ANALYSIS_DIR)
    return {"status": "ok", "regenerated": count, "reports_dir": config.DEEP_ANALYSIS_DIR}


# ── Smart Portfolio ───────────────────────────────────────────────────────────

class SmartPortfolioRequest(BaseModel):
    # Pipeline parameters (mirror AnalyzeRequest)
    min_history: float = 5.0
    max_ipo: float = 10.0
    min_market_cap: Optional[float] = None
    max_pe_by_sector: Optional[Dict[str, float]] = None
    min_price: Optional[float] = None
    no_exchange_filter: bool = False
    industries: Optional[List[str]] = None
    exclude_stocks: Optional[List[str]] = None
    max_pages: int = 200
    skip_scraper: bool = False
    # Smart-portfolio-specific
    target_portfolio_size: int = 10


smart_portfolio_sessions: Dict[str, Dict] = {}


def _run_smart_portfolio_background(session_id: str, req: SmartPortfolioRequest, run_token: Optional[int] = None) -> None:
    """Construct the pipeline command and hand off to the runner."""
    import json as _json
    from smart_portfolio.runner import run_smart_portfolio

    _cleanup_old_sessions(smart_portfolio_sessions)
    smart_portfolio_sessions[session_id] = {
        "status": "running",
        "phase": "pipeline",
        "logs": [],
        "candidates": [],
        "portfolio": [],
        "_created": time.time(),
    }

    root_dir = os.path.dirname(os.path.abspath(__file__))

    # Build same pipeline command as /analyze
    cmd = [sys.executable, "-u", "run_pipeline.py"]
    cmd.append(f"--min-history={req.min_history}")
    cmd.append(f"--min-ipo={req.min_history}")
    cmd.append(f"--max-ipo={req.max_ipo}")
    cmd.append(f"--max-pages={req.max_pages}")
    if req.max_pe_by_sector:
        cmd.append(f"--max-pe-by-sector={_json.dumps(req.max_pe_by_sector)}")
    if req.min_market_cap is not None:
        cmd.append(f"--min-market-cap={req.min_market_cap}")
    if req.min_price is not None:
        cmd.append(f"--min-price={req.min_price}")
    if req.no_exchange_filter:
        cmd.append("--no-exchange-filter")
    industries = req.industries if req.industries is not None else []
    industries_str = ",".join(str(s).strip() for s in industries if s)
    if industries_str:
        cmd.append(f"--industries={industries_str}")
    exclude_str = ",".join(str(s).strip().upper() for s in (req.exclude_stocks or []) if s and str(s).strip())
    if exclude_str:
        cmd.append(f"--exclude-stocks={exclude_str}")
    if req.skip_scraper:
        cmd.append("--skip-scraper")

    try:
        run_smart_portfolio(
            session_id=session_id,
            pipeline_cmd=cmd,
            target_size=req.target_portfolio_size,
            sessions=smart_portfolio_sessions,
            root_dir=root_dir,
        )
    finally:
        if run_token is not None:
            state.end_run(run_token)


@app.post("/smart-portfolio")
async def start_smart_portfolio(req: SmartPortfolioRequest, _: None = Depends(_require_api_key)):
    """Start a Smart Portfolio job: pipeline → deep analysis → filter → optimise."""
    import uuid
    stopped = _stop_running_pipelines()
    run_token = state.begin_run("smart-portfolio")
    session_id = str(uuid.uuid4())[:8]
    threading.Thread(
        target=_run_smart_portfolio_background,
        args=(session_id, req, run_token),
        daemon=True,
    ).start()
    return {"status": "started", "session_id": session_id, "stopped_previous": stopped}


@app.get("/smart-portfolio-status/{session_id}")
def get_smart_portfolio_status(session_id: str, _: None = Depends(_require_api_key)):
    """Return live status, logs, candidate verdicts, and final portfolio weights."""
    _validate_session_id(session_id, "smart-portfolio session")
    if session_id not in smart_portfolio_sessions:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    s = smart_portfolio_sessions[session_id]
    return {
        "status":     s["status"],
        "phase":      s.get("phase", "pipeline"),
        "logs":       "".join(s["logs"]),
        "candidates": s.get("candidates", []),
        "portfolio":  s.get("portfolio", []),
    }


@app.post("/stop")
def stop_process(_: None = Depends(_require_api_key)):
    """Terminate the running stock pipeline process."""
    stopped = _stop_running_pipelines()
    if stopped:
        return {"status": "stopped", "message": "Process terminated.", "stopped": stopped}
    return {"status": "idle", "message": "No process running."}

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8081))
    uvicorn.run(app, host="127.0.0.1", port=port)
