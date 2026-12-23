"""The dispatcher over the real generated rows: every row is reachable, listings stay small, queries stay whitelisted."""

import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

ALL = ("read", "restricted_read", "write", "high_risk")
MARK = "[not yet tested with a live account]"
pytestmark = pytest.mark.skipif(not GO.OPS, reason="no generated rows")


def table(served=ALL):
    return D.Table(GO.OPS, GO.FIELDS, served)


def args_for(row):
    ids, others = D._row_ids(row)
    a = {i: 7 for i in D.IDS if i in ids}
    a["path_args"] = {k: (7 if p["type"] == "integer" else "x") for k, p in others.items()}
    return a


def test_every_row_is_reachable_by_entity_and_ids():
    t = table()
    for name, rows in t.tools.items():
        for row in rows:
            a = args_for(row)
            picked = D.select_row(t, name, row["entity"], a)
            assert (picked["path"] == row["path"] and picked["method"] == row["method"]) or (
                picked["entity"] == row["entity"] and D._row_ids(picked) == D._row_ids(row)
            ), (name, row["path"], picked["path"])
            D.fill_path(picked, a)


def test_tool_names_split_read_write_delete():
    t = table()
    for name, rows in t.tools.items():
        assert len({r["kind"] for r in rows}) == 1 and len({r["cls"] for r in rows}) == 1, name
    assert not [n for n in t.tools if n.endswith("_delete_high_risk")]


def test_listing_is_small_and_gated():
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: True)
    tools = mcp._tool_manager.list_tools()
    assert tools and all(t.description.endswith(MARK) and t.meta["requiresExplicitGrant"] for t in tools)
    assert all(t.name.startswith("cw_") for t in tools)
    assert any(t.name.endswith("_create") for t in tools) and any(t.name.endswith("_restricted") for t in tools)
    size = sum(len(json.dumps({"name": t.name, "description": t.description, "inputSchema": t.parameters})) for t in tools)
    assert size < 400_000


def test_full_listing_stays_under_a_megabyte():
    tools = D.build_tools(Settings(), served=ALL, check_grant=lambda _n: True)
    assert len(tools) > 100
    assert sum(len(d) for _, _, d, _, _ in tools) < 600_000


def run(mcp, name, **args):
    import asyncio

    async def go():
        out = await mcp.call_tool(name, args)
        blocks = out[0] if isinstance(out, tuple) else out
        return json.loads(blocks[0].text)

    return asyncio.run(go())


def test_describe_every_entity_without_a_request():
    t = table()
    for name, rows in t.tools.items():
        for e in t.entities(name)[:3]:
            out = json.loads(D.describe(t, name, e, {}))
            assert "method" in out or "variants" in out


def test_withheld_fields_refused_on_real_schemas(creds):
    row = next(r for r in GO.OPS if r["kind"] == "list" and r["cls"] == "read" and not D._row_ids(r)[0]
               and "conditions" in {p["wire"] for p in r["params"]} and GO.FIELDS.get(r["rs"]))
    name, entity = D.tool_name(row), row["entity"]
    seen = []
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: True, transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json=[])))
    for bad in ("hourlyRate > 1", "company/cost > 1", "customFields/id = 1", "billingRate = 2"):
        res = run(mcp, name, entity=entity, conditions=bad)
        assert res["error"]["code"] == "invalid_argument" and "not allowed" in res["error"]["message"], bad
    assert seen == []
    res = run(mcp, name, entity=entity, conditions="id > 1", orderBy="id desc", fields="id")
    assert "error" not in res, res
    assert dict(seen[-1].url.params)["fields"] == "id"


# ---- hardening ----------------------------------------------------------------------------------------------------


def served(handler, served=ALL):
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: True, served=served, transport=httpx.MockTransport(handler))
    return mcp


def test_answers_drop_withheld_keys_case_insensitively_and_by_module(creds):
    payload = {"id": 1, "name": "x", "BillingRate": 3, "PassWord": "p", "amount": 5, "nested": [{"UserDefinedFields": [1], "ok": 1, "Total": 2}]}
    mcp = served(lambda r: httpx.Response(200, json=payload))
    res = run(mcp, "cw_expense_get", entity="types", id=1) if "cw_expense_get" in {t.name for t in mcp._tool_manager.list_tools()} else None
    if res is not None:
        assert "amount" not in res and "Total" not in json.dumps(res) and res["name"] == "x"
    res = run(mcp, "cw_company_get", entity="countries", id=1)
    assert "error" not in res, res
    assert res["name"] == "x" and "BillingRate" not in res and "PassWord" not in res and "UserDefinedFields" not in json.dumps(res)
    assert res["amount"] == 5  # only withheld in the expense module


@pytest.mark.parametrize("body", [
    {"name": "x", "myAccount": {}}, {"name": "x", "membertemplates": []}, {"emailSetups": 1}, {"SSOConfigurations": 1},
    {"reportingServices": 1}, {"userDefinedFields": []}, {"a": {"customFields": []}}, {"password": "x"},
])
def test_withheld_body_keys_are_refused_before_sending(creds, body):
    seen = []
    mcp = served(lambda r: seen.append(r) or httpx.Response(201, json={"id": 1}))
    res = run(mcp, "cw_company_create", entity="countries", body=body)
    assert res["error"]["code"] == "invalid_argument" and seen == []


def test_patch_path_to_withheld_field_refused(creds):
    seen = []
    mcp = served(lambda r: seen.append(r) or httpx.Response(200, json={"id": 1}))
    res = run(mcp, "cw_company_update", entity="countries", id=1, body=[{"op": "replace", "path": "/customFields", "value": 1}])
    assert res["error"]["code"] == "invalid_argument" and seen == []
    res = run(mcp, "cw_company_update", entity="countries", id=1, body=[{"op": "replace", "path": "/name", "value": "n"}])
    assert "error" not in res and len(seen) == 1


def test_write_echo_is_cleaned(creds):
    mcp = served(lambda r: httpx.Response(201, json={"id": 1, "name": "n", "hourlyRate": 1, "token": "t"}))
    res = run(mcp, "cw_company_create", entity="countries", body={"name": "n"})
    assert res == {"id": 1, "name": "n"}


def test_high_risk_kinds_are_selectable():
    t = table()
    for row in GO.OPS:
        if row["cls"] == "high_risk" and row["kind"] in ("create", "update", "replace", "action"):
            name = D.tool_name(row)
            assert name.endswith("_high_risk") and name in t.tools
            picked = D.select_row(t, name, row["entity"], args_for(row))
            assert picked["kind"] == row["kind"]


def test_parent_id_alias_case_and_slash_normalisation():
    t = table()
    for entity in ("campaigns/activities", "Campaigns/Activities/", "groups/usages"):
        a = {"parent_id": 5}
        row = D.select_row(t, "cw_marketing_list", entity, a)
        assert D.fill_path(row, a).startswith("/marketing/") and "5" in D.fill_path(row, a)
    assert D.select_row(t, "cw_schedule_get", "holidaylists", {"id": 1})["path"].lower() == "/schedule/holidaylists/{id}"
    assert D.select_row(t, "cw_schedule_get", "HolidayLists", {"id": 1}) is not None
    assert D.select_row(t, "cw_company_get", "ENTITYTYPES", {"id": 1}) is not None
    assert D.select_row(t, "cw_marketing_get", "groups/Info", {"id": 2})["entity"] == "groups/info"


def test_spec_typo_path_is_repaired():
    row = {"path": "/finance/agreements/types{id}/copy", "params": [{"wire": "id", "loc": "path", "type": "integer"}]}
    assert D.fill_path(row, {"id": 3}) == "/finance/agreements/types/3/copy"


def test_bulk_delete_needs_conditions(creds):
    seen = []
    mcp = served(lambda r: seen.append(r) or httpx.Response(200, json={"deleted": 1}))
    for name, entity in (("cw_service_delete", "tickets/changelogs"), ("cw_time_delete", "changelogs")):
        for q in (None, {}, {"conditions": " "}, {"conditions": "x"}):
            res = run(mcp, name, entity=entity, query=q)
            assert res["error"]["code"] == "invalid_argument", (name, q)
    assert seen == []
    res = run(mcp, "cw_time_delete", entity="changelogs", query={"conditions": "id < 5"})
    assert "error" not in res and dict(seen[0].url.params)["conditions"] == "id < 5"


def test_multi_status_reported_per_item(creds):
    body = [{"status": 200, "id": 1}, {"status": 400, "error": "bad"}]
    mcp = served(lambda r: httpx.Response(207, json=body))
    res = run(mcp, "cw_procurement_action", entity="purchaseorders/lineitems/bulk", parent_id=3, body=[{"id": 1}, {"id": 2}])
    assert res.get("succeeded") == 1 and res["failed"] == 1 and res["partial"] is True, res
    out = json.loads(D._multi_status(body, "x"))
    assert out["succeeded"] == 1 and out["failed"] == 1 and out["partial"] is True and out["results"][1]["ok"] is False
    assert D._multi_status({"id": 1}, "x") is None


def test_success_false_is_not_done(creds):
    mcp = served(lambda r: httpx.Response(200, json={"success": False, "message": "cannot merge"}))
    res = run(mcp, "cw_service_action_high_risk", entity="tickets/merge", parent_id=1, body={"mergeTicketId": 2})
    assert res["error"]["code"] == "upstream_error" and "not carried out" in res["error"]["message"].lower()
    assert "cannot merge" in res["error"]["message"] and res["error"]["retryable"] is False


def test_download_size_unknown_and_cut(creds):
    row = next(r for r in GO.OPS if r["kind"] == "download")
    name, a = D.tool_name(row), args_for(row)
    mcp = served(lambda r: httpx.Response(200, content=b"a" * 10, headers={"content-type": "text/plain"}))
    res = run(mcp, name, entity=row["entity"], **a)
    assert res["size_bytes"] == 10 and "truncated" not in res
    big = b"a" * (D.DOWNLOAD_MAX_BYTES + 50)
    mcp = served(lambda r: httpx.Response(200, content=big, headers={"content-type": "text/plain"}))
    res = run(mcp, name, entity=row["entity"], **a)
    assert res["truncated"] is True and "rest" in res["note"]


def test_write_descriptions_carry_side_effects():
    tools = {n: d for n, _, d, _, _ in D.build_tools(Settings(), served=ALL, check_grant=lambda _n: True)}
    assert "Irreversible" in tools["cw_service_action_high_risk"]
    assert "replaces the whole record" in tools["cw_company_replace"]
    paths = {(r["method"], r["path"]) for r in GO.OPS}
    assert sum(k in paths for k in D.SIDE_EFFECTS) >= 10
