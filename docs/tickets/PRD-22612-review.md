# PRD-22612 · Code review

## Round 1 · 2026-12-02 · reviewed dev/PRD-22612 @ 149c42b (base d463d87)

Verdict: approved
Status: frozen @ 149c42b

### Findings
1. [suggestion] src/connectwise_manage_mcp/tools/tickets.py:92 — `member_id` is local to tickets.py; move it to `_common.py` if another tool needs member resolution (already noted in the design).
2. [suggestion] tests/fixtures + TC-CWT-008 — the `inactiveFlag` condition name is only covered by a mocked assertion; verify on a real ConnectWise account when one is available (manual case untested, not a blocker per the vendor-mcp rule).

Checked: credentials stay in per-request headers, no shared state; identifier escaped through `quote()` (test covers a double quote); blank/unknown owner returns `invalid_argument` naming the identifier before any POST; no-owner path makes no lookup and sends no `owner` key; additive optional parameter, baseline and snapshot tests updated (only `owner` added); no Chinese text in repo; Self-test has tests run on code synced with main (104 passed) and a tools/list result.
