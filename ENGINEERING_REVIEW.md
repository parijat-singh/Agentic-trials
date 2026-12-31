# Stock Analysis engineering baseline

The owner has disabled Google Cloud. Target a single Windows laptop. Run the API on 127.0.0.1 using port 8081 by default. The local workflow skips deployment. Cloud configuration is retained for historical reference only.

Reviewed main at 5f545e420ac0a4f3ac93bfe18fedb5737ef81354. GitHub origin parijat-singh/Agentic-trials returned this commit for HEAD and refs/heads/main. Read connectivity verified. Push rights and deployed revision are unknown. Existing untracked .claude/, .coverage, cerebras_agent/ and three test output files were left alone.

## Architecture and data flow

The application is a Python monolith with a single HTML/JavaScript client in static/index.html. Uvicorn serves FastAPI routes in api_server.py. Pydantic validates requests. The client starts analyses, polls status and retrieves results. The API combines background threads, subprocess management and in-memory session dictionaries. CLI entry points also run independently.

| Workflow | Implementation and boundaries |
| --- | --- |
| Stocks | /analyze → run_pipeline.py → stock_agent discovery, price history, SQLite and filters → financial_engine risk-free rate, Sharpe ranking and sector selection → portfolio_optimizer constrained Sharpe optimization → report_generator/create_report.py. /status and /stop operate on shared state. |
| Historical analysis | backtester loads three-year data, screens consecutive growth and optimizes total return using SciPy SLSQP. Verify training and evaluation dates before interpreting results as out-of-sample. |
| Comparison | /portfolio-compare uses portfolio_compare.py to convert holding amounts into portfolio metrics and compare performance, including partial IPO histories. |
| Funds | /etf-analyze and /mf-analyze invoke separate run_*_pipeline.py scripts. Each agent scrapes a universe, fetches prices and metadata, caches in SQLite and filters. Corresponding engines rank by Sharpe. Report modules produce fund summaries. Each family has session status and log routes. |
| Research | /sec-download maps tickers to CIKs and caches EDGAR filings. /deep-analysis combines extracted sections with market data, calls OpenAI with Anthropic fallback and writes reports. HTML can be regenerated. smart_portfolio reads verdicts and uses buy signals in portfolio selection. |
| Utilities | simple_agent is a separate tool-calling example with calculator and time tools. Untracked cerebras_agent includes file writing and Python execution. Keep it separate from the service. stock_agent debug, repair and provider probes plus root test runners are operational utilities. |

Pandas and NumPy handle time series. SciPy handles optimization. Requests, Beautiful Soup, lxml, html5lib and yfinance support acquisition. Markdown, tabulate and plotting dependencies support presentation. config.py separates local SQLite under LOCALAPPDATA from configurable data, archive, fund session and research directories. Drive availability affects path selection. Docker sets DATA_DIR under /tmp. Shared CSV outputs and process memory are unsuitable as durable cross-instance state.

## Observed checks

Source inventory and Python syntax inspection covered tracked Python modules and the local coding agent. Review focused on entry points, data flow, configuration, packaging and tests. No live provider workflow, browser interaction, container build, production inspection or penetration test was performed.

- Windows Python 3.14.11, temporary tracked-source copy without .env. FastAPI TestClient returned 200 for /, /openapi.json and /status. Setting a dummy key made anonymous /status return 401.
- 136 tests passed in 30.74 seconds. Coverage measured 44.03% of 4,349 statements in the isolated copy. The command failed the 70% pyproject.toml gate. Both Actions workflows override it to 25%. Different source inventories can change coverage.
- pip check passed for installed packages. Declared anthropic, markdown, pytest-asyncio and pip-audit were absent. Anthropic fallback is unavailable locally. Requirements are largely unpinned.
- Direct installed versions flagged by PyPI release metadata, excluding withdrawn entries, are [requests 2.32.5](https://pypi.org/pypi/requests/2.32.5/json), [lxml 6.0.2](https://pypi.org/pypi/lxml/6.0.2/json), [python-dotenv 1.2.1](https://pypi.org/pypi/python-dotenv/1.2.1/json) and [pytest 9.0.2](https://pypi.org/pypi/pytest/9.0.2/json). These are advisory matches. Applicability and transitive packages remain to be checked.

## Prioritized backlog and acceptance tests

| Priority | Evidence and change | Completion check |
| --- | --- | --- |
| P1 local access | Keep the launcher on loopback. Review optional key coverage for reports and restrict SEC file paths to approved directories. | Check bind address, key handling and path validation. |
| P0 data integrity | config.py changes curl_cffi session defaults to disable TLS verification across platforms. Restore certificate checks and configure trusted CAs. Prevent .env overriding production settings. | Verify trusted connections and rejection of untrusted certificates on Windows and Linux. |
| P0 dependencies | Review flagged packages, select patched compatible versions, lock resolved runtime and test dependencies separately and audit both with pip-audit. | Clean installs pass dependency checks, advisory review and regression tests. |
| P1 local setup | Restore missing local dependencies and document database and archive paths, including any synced folders. | Verify imports and read existing history without relocating files. |
| P1 job reliability | Shared files and global stop can interfere with overlapping jobs. | Test cancellation, sleep and restart. Prevent duplicate paid requests and incomplete reports. |
| P1 calculation quality | Extend tests for mutual funds, comparisons, SEC extraction, model fallback, rendered HTML and smart verdicts. Reconcile CI coverage with the project target. | Use fixed prices and hand-computed expectations for annualization, zero volatility, IPOs, missing quotes, weight constraints and chronological holdouts. Escape untrusted output. Raise CI in measured steps toward 70%. |
| P2 maintainability | Split API routers from orchestration. Extract common fund fetch, cache and ranking interfaces while retaining asset-specific rules. | Golden fixtures preserve API schemas, rankings, CLI behavior and reports. |

Keep one FastAPI process and local SQLite. Separate calculation code from network calls and UI handlers. Use per-run folders and local job records for recovery. Preserve existing archives and test backups before data migrations.

## Integrations and operating costs

Yahoo Finance, CompaniesMarketCap, Wikipedia and Stooq appear across acquisition and diagnostic code. Treat scraping as fragile. Check usage rights, monitor freshness and schema changes, use bounded retries and cache by symbol and date. For [EDGAR](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data), verify identifying headers and enforce aggregate pacing across workers. Use recorded fixtures for CI. Keep live canaries opt-in.

Exclude hosted infrastructure from the laptop operating budget. Monitor local disk usage and cache growth. Running locally still sends requests to external providers. Existing paths may sync through OneDrive or Google Drive.

For AI research, sum input and output tokens separately across primary, retry and fallback calls, multiply each by the applicable model rate per million and divide by one million. See [OpenAI pricing](https://developers.openai.com/api/docs/pricing) and [Anthropic pricing](https://www.anthropic.com/pricing). Verify configured model availability before paid use. Track tokens, duration, cache hits and errors by job without logging prompts or holdings. Cap symbols, retries and tokens per job. Cache by filing, market snapshot, prompt version and model. Alert on monthly spend and enforce an application budget before dispatch.
