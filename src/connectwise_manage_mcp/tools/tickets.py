# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
"""Service tickets, their notes and configuration associations."""

import asyncio
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from ..api import ApiError, CWClient, unclear
from ..config import Settings
from ._common import (
    CREATE,
    DESTRUCTIVE,
    READ,
    UPDATE,
    Operations,
    Page,
    PageSize,
    ToolInputError,
    add_get,
    add_search,
    body,
    clean,
    join_conditions,
    list_result,
    paging,
    patch_ops,
    quote,
    ref,
    run,
    seg,
)

CHILD_TICKET_LIMIT = 10


class ConfigurationChange(BaseModel):
    action: Literal["add", "remove"] = Field(description="Add or remove the ticket association")
    configurationId: int = Field(description="Existing configuration object ID", gt=0)


def note_flags(detail: bool | None, internal: bool | None, resolution: bool | None) -> dict[str, bool]:
    """ConnectWise needs at least one of the three note flags; default to a discussion note."""
    if not (detail or internal or resolution):
        detail = True
    return {
        "detailDescriptionFlag": bool(detail),
        "internalAnalysisFlag": bool(internal),
        "resolutionFlag": bool(resolution),
    }


async def notes_with_children(
    client: CWClient, ticket_path: str, ticket_id: str, page: int, size: int
) -> dict[str, Any]:
    """Notes of one ticket; on page 1 also the first notes page of up to 10 child tickets."""
    rows, has_next = await client.get_page(
        f"{ticket_path}/{ticket_id}/notes", {"page": page, "pageSize": size, "orderBy": "id asc"}
    )
    result = list_result(rows, page, size, has_next)
    if page != 1:
        return result
    try:
        children, _ = await client.get_page(
            ticket_path,
            {"conditions": f"parentTicketId = {ticket_id}", "fields": "id,summary", "pageSize": CHILD_TICKET_LIMIT},
        )
    except ApiError as exc:
        if exc.code != "invalid_argument":
            raise
        return result
    child_notes = []
    for child in children:
        child_id = seg(child.get("id"))
        notes, more = await client.get_page(
            f"{ticket_path}/{child_id}/notes", {"page": 1, "pageSize": size, "orderBy": "id asc"}
        )
        child_notes.append(
            {
                "ticketId": int(child_id),
                "summary": child.get("summary"),
                "notes": clean(notes),
                "has_more": more if more is not None else len(notes) >= size,
            }
        )
    if child_notes:
        result["child_tickets"] = child_notes
    return result


async def member_id(client: CWClient, identifier: str) -> int:
    """Resolve an active member identifier to its id; unknown identifiers raise before any write (PRD-22612)."""
    rows, _ = await client.get_page(
        "/system/members",
        {
            "conditions": f"identifier = {quote(identifier)} and inactiveFlag = false",
            "fields": "id,identifier",
            "pageSize": 1,
        },
    )
    if not rows or not isinstance(rows[0], dict) or rows[0].get("id") is None:
        raise ToolInputError(
            f'No active ConnectWise member with identifier "{identifier}". Check it with cw_search_members.'
        )
    return int(rows[0]["id"])


_NAME_FIELDS = ("board", "status", "priority", "type", "company")


async def _by_name(client: CWClient, field: str, path: str, name: str) -> int:
    """One exact name match -> id; none or several raise before any write (PRD-22755)."""
    rows, _ = await client.get_page(path, {"conditions": f"name = {quote(name)}", "fields": "id,name", "pageSize": 2})
    rows = [r for r in rows if isinstance(r, dict) and r.get("id") is not None]
    if not rows:
        raise ToolInputError(f'No ConnectWise {field} named "{name}". Check it with the matching cw_list_* tool.')
    if len(rows) > 1:
        raise ToolInputError(f'More than one ConnectWise {field} is named "{name}". Pass {field}Id instead.')
    return int(rows[0]["id"])


async def resolve_refs(
    client: CWClient, ids: dict[str, int | None], names: dict[str, str | None]
) -> dict[str, int | None]:
    """Turn ``<field>Name`` arguments into ids in at most two parallel rounds (PRD-22755).

    Round 1: board, priority, company. Round 2: status and type, scoped to the board. The id/name
    combinations are validated first, so a bad combination makes no request.
    """
    out = dict(ids)
    for field in _NAME_FIELDS:
        name = names.get(field)
        if name is None:
            continue
        if ids.get(field) is not None:
            raise ToolInputError(f"Give either {field}Id or {field}Name, not both.")
        if not name.strip():
            raise ToolInputError(f"{field}Name must not be empty.")
    if (names.get("status") is not None or names.get("type") is not None) and (
        ids.get("board") is None and names.get("board") is None
    ):
        needs = "statusName" if names.get("status") is not None else "typeName"
        raise ToolInputError(f"{needs} needs a board: pass boardId or boardName.")

    async def resolve(field: str, path: str) -> None:
        out[field] = await _by_name(client, field, path, names[field].strip())

    round1 = {"board": "/service/boards", "priority": "/service/priorities", "company": "/company/companies"}
    await asyncio.gather(*(resolve(f, p) for f, p in round1.items() if names.get(f) is not None))
    board = out.get("board")
    round2 = {"status": f"/service/boards/{board}/statuses", "type": f"/service/boards/{board}/types"}
    await asyncio.gather(*(resolve(f, p) for f, p in round2.items() if names.get(f) is not None))
    return out


def register(mcp: FastMCP, settings: Settings) -> None:
    add_search(
        mcp,
        settings,
        name="cw_search_tickets",
        description=(
            "Search service tickets in ConnectWise Manage. Use 'conditions' for CW query syntax, e.g. "
            'status/name != "Closed" or company/name = "Acme" (single quotes are converted).'
        ),
        path="/service/tickets",
    )
    add_get(
        mcp,
        settings,
        name="cw_get_ticket",
        description="Get a specific service ticket by ID.",
        path="/service/tickets/{id}",
        id_help="Ticket ID",
    )

    @mcp.tool(
        name="cw_create_ticket",
        description=(
            "Create a new service ticket. Set parentTicketId to create it as a child of another ticket. "
            "Pass board, status, priority, type and company either as IDs (cw_list_boards, cw_list_statuses, "
            "cw_list_priorities, cw_list_ticket_types, cw_search_companies) or as exact names "
            "(boardName, statusName, priorityName, typeName, companyName), which saves the lookups; "
            "not both for one field. Subtypes and items: cw_list_ticket_subtypes, cw_list_ticket_items. "
            "Set owner to a member identifier (e.g. jsmith); an unknown one is rejected, no ticket is created."
        ),
        annotations=CREATE,
        structured_output=False,
    )
    async def cw_create_ticket(
        summary: Annotated[str, Field(description="Ticket summary/title (max 100 characters)")],
        boardId: Annotated[int | None, Field(description="Service board ID")] = None,
        companyId: Annotated[int | None, Field(description="Company ID to associate")] = None,
        contactId: Annotated[int | None, Field(description="Contact ID to associate")] = None,
        statusId: Annotated[int | None, Field(description="Status ID")] = None,
        priorityId: Annotated[int | None, Field(description="Priority ID")] = None,
        typeId: Annotated[int | None, Field(description="Type ID")] = None,
        subTypeId: Annotated[int | None, Field(description="SubType ID")] = None,
        itemId: Annotated[int | None, Field(description="Item ID (see cw_list_ticket_items)")] = None,
        initialDescription: Annotated[str | None, Field(description="Initial ticket description")] = None,
        parentTicketId: Annotated[
            int | None,
            Field(description="Parent ticket ID; the new ticket becomes its child. Omit to leave unparented."),
        ] = None,
        owner: Annotated[
            str | None,
            Field(
                description="ConnectWise member identifier of the ticket owner, e.g. jsmith. "
                "Look up identifiers with cw_search_members. Omit to leave the ticket unassigned."
            ),
        ] = None,
        boardName: Annotated[str | None, Field(description="Board name instead of boardId (exact match)")] = None,
        statusName: Annotated[
            str | None, Field(description="Status name instead of statusId (exact match on the board)")
        ] = None,
        priorityName: Annotated[str | None, Field(description="Priority name instead of priorityId")] = None,
        typeName: Annotated[
            str | None, Field(description="Type name instead of typeId (exact match on the board)")
        ] = None,
        companyName: Annotated[str | None, Field(description="Company name instead of companyId")] = None,
        automaticEmailContactFlag: Annotated[
            bool | None,
            Field(
                description="Whether ConnectWise e-mails the ticket contact automatically about this ticket. "
                "false: it does not. Omit to use the service board's default."
            ),
        ] = None,
        automaticEmailCcFlag: Annotated[
            bool | None,
            Field(description="Same for the ticket's CC addresses. Omit to use the service board's default."),
        ] = None,
    ) -> str:
        async def handler(client: CWClient):
            if not summary.strip():
                raise ToolInputError("summary must not be empty.")
            if owner is not None and not owner.strip():
                raise ToolInputError("owner must not be empty; omit it to leave the ticket unassigned.")
            ids = await resolve_refs(
                client,
                {"board": boardId, "company": companyId, "status": statusId, "priority": priorityId, "type": typeId},
                {
                    "board": boardName,
                    "company": companyName,
                    "status": statusName,
                    "priority": priorityName,
                    "type": typeName,
                },
            )
            # PRD-22612: resolve the owner first so an unknown member never yields an unassigned ticket.
            owner_id = await member_id(client, owner.strip()) if owner is not None else None
            payload = body(
                summary=summary,
                board=ref(ids["board"]),
                company=ref(ids["company"]),
                contact=ref(contactId),
                status=ref(ids["status"]),
                priority=ref(ids["priority"]),
                type=ref(ids["type"]),
                subType=ref(subTypeId),
                item=ref(itemId),
                owner=ref(owner_id),
                initialDescription=initialDescription,
                parentTicketId=int(seg(parentTicketId)) if parentTicketId is not None else None,
                automaticEmailContactFlag=automaticEmailContactFlag,
                automaticEmailCcFlag=automaticEmailCcFlag,
            )
            return clean(await client.post("/service/tickets", payload))

        return await run(settings, handler, "cw_create_ticket")

    @mcp.tool(
        name="cw_update_ticket",
        description=(
            "Update an existing service ticket using JSON Patch operations, e.g. "
            "[{op: 'replace', path: 'status/id', value: 5}] or path 'summary'."
        ),
        annotations=UPDATE,
        structured_output=False,
    )
    async def cw_update_ticket(
        id: Annotated[int, Field(description="Ticket ID")],
        operations: Operations,
    ) -> str:
        async def handler(client: CWClient):
            ops, replace_only = patch_ops(operations)
            return clean(await client.patch(f"/service/tickets/{seg(id)}", ops, idempotent=replace_only))

        return await run(settings, handler)

    @mcp.tool(
        name="cw_get_ticket_notes",
        description=(
            "Get notes on a service ticket, oldest first. Page 1 also lists notes of up to 10 child tickets "
            "under child_tickets."
        ),
        annotations=READ,
        structured_output=False,
    )
    async def cw_get_ticket_notes(
        id: Annotated[int, Field(description="Ticket ID")],
        page: Page = None,
        pageSize: PageSize = None,
    ) -> str:
        number, size = paging(page, pageSize)

        async def handler(client: CWClient):
            return await notes_with_children(client, "/service/tickets", seg(id), number, size)

        return await run(settings, handler)

    @mcp.tool(
        name="cw_add_ticket_note",
        description=(
            "Add a note to a service ticket: detailDescriptionFlag (discussion, the default), "
            "internalAnalysisFlag (internal only) or resolutionFlag. Nobody is emailed unless you set "
            "emailContactFlag, emailResourceFlag or emailCcFlag (with emailCc). processNotifications is sent "
            "as true only when an email flag is true, unless you set it yourself; false suppresses delivery."
        ),
        annotations=CREATE,
        structured_output=False,
    )
    async def cw_add_ticket_note(
        id: Annotated[int, Field(description="Ticket ID")],
        text: Annotated[str, Field(description="Note text content")],
        detailDescriptionFlag: Annotated[
            bool | None, Field(description="Discussion note (default when no flag)")
        ] = None,
        internalAnalysisFlag: Annotated[
            bool | None, Field(description="Internal analysis only (default: false)")
        ] = None,
        resolutionFlag: Annotated[bool | None, Field(description="Resolution note (default: false)")] = None,
        customerUpdatedFlag: Annotated[
            bool | None, Field(description="Flag that the customer was updated (default: false)")
        ] = None,
        emailContactFlag: Annotated[
            bool | None, Field(description="Email the ticket contact. Never defaults to true.")
        ] = None,
        emailResourceFlag: Annotated[
            bool | None, Field(description="Email ticket resources. Never defaults to true.")
        ] = None,
        emailCcFlag: Annotated[
            bool | None, Field(description="Email the addresses in emailCc. Never defaults to true.")
        ] = None,
        emailCc: Annotated[
            str | None, Field(description="CC email addresses. Nobody is emailed unless emailCcFlag is true.")
        ] = None,
        processNotifications: Annotated[
            bool | None,
            Field(description="Force notification processing on or off. Omit to derive it from the email flags."),
        ] = None,
    ) -> str:
        async def handler(client: CWClient):
            if not text.strip():
                raise ToolInputError("text must not be empty.")
            payload: dict[str, Any] = {
                "text": text,
                **note_flags(detailDescriptionFlag, internalAnalysisFlag, resolutionFlag),
            }
            payload.update(
                body(
                    customerUpdatedFlag=customerUpdatedFlag,
                    emailContactFlag=True if emailContactFlag else None,
                    emailResourceFlag=True if emailResourceFlag else None,
                    emailCcFlag=True if emailCcFlag else None,
                    emailCc=emailCc,
                )
            )
            notify = processNotifications
            if notify is None and (emailContactFlag or emailResourceFlag or emailCcFlag):
                notify = True
            if notify is not None:
                payload["processNotifications"] = notify
            return clean(await client.post(f"/service/tickets/{seg(id)}/notes", payload))

        return await run(settings, handler)

    @mcp.tool(
        name="cw_get_ticket_configurations",
        description=(
            "Get configuration references associated with a service ticket, one page at a time "
            "(default: page 1, 25 results). Returns id and deviceIdentifier; use cw_get_configuration for details."
        ),
        annotations=READ,
        structured_output=False,
    )
    async def cw_get_ticket_configurations(
        id: Annotated[int, Field(description="Service ticket ID", gt=0)],
        page: Page = None,
        pageSize: PageSize = None,
        conditions: Annotated[str | None, Field(description="ConnectWise conditions query string")] = None,
        orderBy: Annotated[str | None, Field(description="Field to order by (e.g. 'id asc')")] = None,
    ) -> str:
        number, size = paging(page, pageSize)

        async def handler(client: CWClient):
            params = {
                "page": number,
                "pageSize": size,
                "conditions": join_conditions(conditions),
                "orderBy": orderBy,
            }
            rows, has_next = await client.get_page(f"/service/tickets/{seg(id)}/configurations", params)
            return list_result(rows, number, size, has_next)

        return await run(settings, handler)

    @mcp.tool(
        name="cw_update_ticket_configurations",
        description=(
            "Add or remove configuration associations on a service ticket. Operations run in order, no rollback. "
            "Each result has executed, outcome (done, not_executed, unknown, skipped) and retryable. Stops at the "
            "first rate limit (429, not executed) or unknown outcome (may have run: check with "
            "cw_get_ticket_configurations); the rest are skipped. "
            "Also returns completed, unknown, notRun (to resend), next. "
            "Other refusals do not stop the run; failed > 0 if any op did not succeed."
        ),
        annotations=DESTRUCTIVE,
        structured_output=False,
    )
    async def cw_update_ticket_configurations(
        id: Annotated[int, Field(description="Service ticket ID", gt=0)],
        operations: Annotated[
            list[ConfigurationChange],
            Field(description="Nonempty ordered list of configuration association changes", min_length=1),
        ],
    ) -> str:
        async def handler(client: CWClient):
            ticket = seg(id)
            results: list[dict[str, Any]] = []
            stopped = False
            for change in operations:
                config = int(seg(change.configurationId))
                entry: dict[str, Any] = {"action": change.action, "configurationId": config}
                if stopped:
                    results.append({**entry, "success": False, "executed": False, "outcome": "skipped"})
                    continue
                # client.changed is call-wide; judge each operation on its own.
                client.changed = False
                try:
                    if change.action == "add":
                        answer = await client.post(f"/service/tickets/{ticket}/configurations", {"id": config})
                        if not answer:
                            raise unclear("ConnectWise returned an empty answer")
                    else:
                        await client.delete(f"/service/tickets/{ticket}/configurations/{config}")
                    results.append({**entry, "success": True, "executed": True, "outcome": "done"})
                except ApiError as exc:
                    maybe_ran = client.changed or exc.message.startswith("Result unknown")
                    error = {"code": exc.code, "message": exc.message}
                    if maybe_ran:
                        results.append(
                            {**entry, "success": False, "executed": False, "outcome": "unknown",
                             "retryable": False, "error": error}
                        )
                        stopped = True
                    else:
                        results.append(
                            {**entry, "success": False, "executed": False, "outcome": "not_executed",
                             "retryable": exc.retryable, "error": error}
                        )
                        stopped = exc.retryable
            failed = sum(1 for r in results if not r["success"])

            def brief(*states: str, retryable: bool | None = None) -> list[dict[str, Any]]:
                return [
                    {"action": r["action"], "configurationId": r["configurationId"]}
                    for r in results
                    if r["outcome"] in states and (retryable is None or r.get("retryable") == retryable)
                ]

            retry = brief("not_executed", retryable=True)
            unknown, not_run = brief("unknown"), retry + brief("skipped")
            out: dict[str, Any] = {
                "ticketId": int(ticket),
                "results": results,
                "succeeded": len(results) - failed,
                "failed": failed,
                "completed": brief("done"),
                "unknown": unknown,
                "notRun": not_run,
            }
            if unknown:
                out["next"] = (
                    "Operation may already have been carried out. Check the current associations with "
                    "cw_get_ticket_configurations first, then resend only what is still missing, "
                    "together with the notRun operations."
                )
            elif retry:
                out["next"] = (
                    "Rate limited, not executed. Wait a moment, then resend the notRun operations "
                    "(the rate-limited one and those after it); the completed ones need no repeat."
                )
            elif not_run:
                out["next"] = "Resend the notRun operations; the completed ones need no repeat."
            return out

        return await run(settings, handler)
