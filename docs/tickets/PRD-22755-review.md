# PRD-22755 · Code review

Status: frozen @ c449f88

## Round 1 · 2026-12-10 · reviewed dev/PRD-22755 c449f88 (base cefc472, inferred from the Handoff "synced with main")

Verdict: approved

### Findings
1. [suggestion] src/connectwise_manage_mcp/tools/_common.py:65 — `run()` defaults the tool name to `-`, so tools other than `cw_create_ticket`, `add_search` and `add_get` log `tool=-`. The technical design accepts this explicitly; passing the name from the remaining 48 call sites can be a follow-up.
2. [suggestion] src/connectwise_manage_mcp/tools/tickets.py:151 — `resolve_refs` is validated before any request (id/name conflict, empty name, status/type without a board), so bad input makes no HTTP call (AC4, AC5). Good; no change needed. A later card could reuse it for `cw_update_ticket` if the timing log shows it matters (design follow-up).

### Checks
- Credentials come from request headers only; the timing log line carries tool name, durations, counts and outcome code, no argument values or credentials (AC7).
- Names go through `quote()`; no match or several matches raise `ToolInputError` before the POST (AC3). Calls with ids only send the same requests as before (AC2).
- Lookups run in at most two parallel rounds (board/priority/company, then status/type scoped to the board) (AC6).
- Tool snapshot gained only optional parameters; no tool or parameter removed or renamed (AC8). Tests cover AC1-AC8; AC9 is a manual check that needs a phone line and a real account, recorded as not run in Self-test.
- Self-test has results on code synced with main, and the `tools/list` result. No Chinese text in the repo changes.
