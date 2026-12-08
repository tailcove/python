# AGENTS.md

Notes for coding assistants (Cursor, Claude Code, Copilot, Codex and others). The first part is for adding this
package to a Python app. The second is for working on the package itself.

## Adding Tailcove to a Python app

Requirements: Python 3.9 or newer. No other dependencies.

1. Add it with the project's tool (`pip install tailcove`, `uv add tailcove`, `poetry add tailcove`) and to the
   project's requirements file if it has one.

2. Put the source's ingest token in an environment variable named `TAILCOVE_TOKEN`. Ask the person for the token if you
   don't have it; never invent one.

3. Add the handler to the logging setup the app already has. Pick one:

   **Django**: add a `tailcove` handler to `LOGGING` in `settings.py` and list it next to the existing handlers:

   ```python
   "handlers": {
       "tailcove": {"class": "tailcove.TailcoveHandler", "token": os.environ["TAILCOVE_TOKEN"]},
   },
   "root": {"handlers": ["console", "tailcove"], "level": "INFO"},
   ```

   **Flask**:

   ```python
   app.logger.addHandler(TailcoveHandler(token=os.environ["TAILCOVE_TOKEN"]))
   ```

   **Anything else** (FastAPI, scripts, workers): add it to the root logger once, at startup:

   ```python
   import logging, os
   from tailcove import TailcoveHandler

   logging.getLogger().addHandler(TailcoveHandler(token=os.environ["TAILCOVE_TOKEN"]))
   ```

4. Send one test line and ask the person to check it arrives in Tailcove's Live tail.

### Rules

- Keep the token in the environment (`.env`, the platform's secret settings), never in code or git. Add
  `TAILCOVE_TOKEN=` without a value to `.env.example`.
- Keep the app's existing handlers. Tailcove is added next to them, not swapped in.
- Put the changing values in `extra={...}` and keep the message the same every time
  (`logger.info("order placed", extra={"order_id": 42})`), so lines can be counted and searched.
- Log exceptions with `logger.exception(...)` or `exc_info=True`: they arrive as structured exceptions and group into
  one issue.
- Buffered records are sent when the program exits normally. A process killed hard can lose the last batch; call
  `handler.flush()` at a clean stopping point if that matters.

The README lists every argument (`batch_size`, `secret_keys`, `before_send` and the rest).

## Working on this package

```bash
pip install -e ".[dev]"
pytest
```

- Code is in `src/tailcove/`, tests in `tests/` (pytest). Every change comes with a test.
- Supports Python 3.9 and up, and has no runtime dependencies. Keep it that way.
- Logging must never break the host app: failures go through `handleError()`, never raised into the caller.
- Changes go through a pull request to `main`. A new version is tagged and published automatically after a green
  `main`.
