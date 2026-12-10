# PRD-22755 · Code review (rework r2)

Status: frozen @ 0a55228

## Round 2 · 2026-12-10 · reviewed dev/PRD-22755 0a55228 (code 090e715; base 29d289e, main synced)

Verdict: approved

### Findings
1. [suggestion] src/connectwise_manage_mcp/tools/_common.py:34 — `NamedFastMCP.tool` wraps every handler with `await fn(...)`, so a future synchronous tool function would fail at call time. All current tools are async; consider a note in AGENTS.md.

### Checks
- Round-1 finding 1 (`tool=-` on most tools) is closed: the name is set per call through a `ContextVar` at registration; no handler or call-site edits; `asyncio.gather` lookups inherit the context.
- Timing line still carries tool name, counts and durations only; no arguments or credentials (AC10). Tool contract unchanged (snapshot unchanged, 94 tools).
- Re-ran in review: `uv run pytest -q` 115 passed; `ruff check .` pass; no Chinese text in src, tests or README.
- TC-CWT-109/111/112 are manual cases that need an INT ConnectWise connection; recorded not run in Self-test, not a code defect.
