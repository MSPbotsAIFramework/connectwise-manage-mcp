# cw_create_ticket accepts names, and every tool call logs its timing (PRD-22755)

`cw_create_ticket` has five optional parameters: `boardName`, `statusName`, `priorityName`, `typeName` and
`companyName`. Each is resolved to an id with one exact-name lookup, so an agent no longer needs a separate
list call per id before the create. Lookups run in at most two parallel rounds: board, priority and company
first, then status and type of that board. Giving both the id and the name of a field, `statusName` or
`typeName` without a board, or a name with no match or several matches returns `invalid_argument` and no
ticket is created. Calls that pass ids only send the same requests as before.

Every tool call now writes one INFO log line, `tool=<name> ms=<n> cw_requests=<n> cw_ms=<n> outcome=<code>`,
with durations and counts only (no arguments, no credentials), so tool time can be told apart from model time.
Purely additive: no tool or parameter was removed or renamed.

PRD-22755 round 2: the timing line names every tool (not only search, get and create); the name is set per call when the tool is registered.
