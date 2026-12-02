# cw_create_ticket accepts an owner (PRD-22612)

Added an optional `owner` parameter (ConnectWise member identifier, e.g. `jsmith`) to
`cw_create_ticket`. The identifier is resolved with one `GET /system/members` call
(active members only) and sent as `owner: {"id": <id>}` on create. An unknown or
inactive identifier returns `invalid_argument` naming it, and no ticket is created;
a blank `owner` is rejected the same way. Without `owner` the request is unchanged
and no lookup is made. Purely additive: no tool or parameter was removed or renamed.
