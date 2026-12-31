# Stock Analysis project instructions

Preserve existing behavior, including API and CLI defaults, filtering rules, financial calculations, report formats and archive compatibility. Read ENGINEERING_REVIEW.md for the baseline and verify current code before changing it.

## User boundaries

- This is a single-user Windows laptop application. Google Cloud is disabled. Keep the server on loopback. Do not enable deployment or introduce hosted infrastructure. Preserve existing data locations. Local execution still uses external market and AI services.

- Do not delete files, deploy, or merge significant changes without explicit approval. Never expose credentials. Do not push to main or master without deployment approval. Older workflow revisions can deploy on push.
- Inspect git status first. Preserve unrelated edits and untracked work. Stage only intended files. Keep local settings, databases, holdings, reports, logs and test output out of commits.
- Never print .env or key values, including in diagnostics. Redact provider errors and sensitive paths. Use dummy credentials and fixtures. Ask before spending money or transmitting private data to a provider.

## Local work

- Run from the repository root. On Windows use venv\Scripts\python.exe in place of python. Use the existing laptop virtual environment.
- For isolated runs copy tracked source, static assets, tests and pyproject.toml into a fresh temporary directory. Omit .env, set LOCALAPPDATA and DATA_DIR to that temporary root and check drive overrides in config.py. Importing config creates directories. api_server loads local .env with override enabled.
- Start locally with python -m uvicorn api_server:app --host 127.0.0.1 --port 8081. Check / and /status. Avoid pipeline triggers during startup checks. Use X-API-Key when configured.
- Run affected tests first, then python -m pytest tests --cov=. --cov-report=term-missing and python -m pip check. Report assertion failures separately from coverage. Do not lower thresholds. Use tests/ for routine checks. Standalone scripts may contact providers or write data.
- Mock network, subprocesses and model calls in tests. Add regression fixtures for changed calculations and verify units, dates, missing data and benchmark alignment. Update local dependencies and tests when imports change.
- Document behavior changes, remaining risks and checks actually run. Review git diff and git status before handoff.
