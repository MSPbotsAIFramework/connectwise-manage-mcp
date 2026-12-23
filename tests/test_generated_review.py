"""Cross-module checks of the generated dispatcher: bulk filters, withheld names, side effects, paths, booleans, downloads."""

import asyncio
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

ALL = ("read", "restricted_read", "write", "high_risk")
TABLE = D.Table(GO.OPS, GO.FIELDS, ALL)


def serve(handler):
    mcp = FastMCP("t")
    D.register(mcp, Settings(max_retries=1, call_budget_seconds=10), check_grant=lambda _n: True, served=ALL,
               transport=httpx.MockTransport(handler))
    return mcp


def run(mcp, name, **args):
    async def go():
        out = await mcp.call_tool(name, args)
        blocks = out[0] if isinstance(out, tuple) else out
        return json.loads(blocks[0].text)

    return asyncio.run(go())


BULK = [("cw_service_delete", "tickets/changelogs"), ("cw_time_delete", "changelogs"), ("cw_company_delete", "configurations/bulk")]


@pytest.mark.parametrize("name,entity", BULK)
@pytest.mark.parametrize("cond", ['password = "x"', 'customFields = 1', 'hourlyRate > 1', 'userName = "a"', "id < 5 or secret = 1",
                                  'name = "x" and id = (1)', "foo(id) = 1", "id < 5; drop"])
def test_bulk_delete_filters_go_through_the_whitelist(creds, name, entity, cond):
    seen = []
    mcp = serve(lambda r: seen.append(r) or httpx.Response(200, json={}))
    res = run(mcp, name, entity=entity, query={"conditions": cond})
    assert res["error"]["code"] == "invalid_argument", res
    assert seen == []


def test_bulk_delete_sends_the_rebuilt_filter(creds):
    seen = []
    mcp = serve(lambda r: seen.append(r) or httpx.Response(200, json={}))
    res = run(mcp, "cw_time_delete", entity="changelogs", query={"conditions": "ID<5"})
    assert "error" not in res, res
    assert dict(seen[0].url.params)["conditions"] == "id < 5"


@pytest.mark.parametrize("key", ["userName", "user_name", "clientId", "client-id"])
def test_bare_login_and_client_id_are_withheld(key):
    assert GO.withheld(key, "system") and GO.withheld(key, "company")
    assert D._tidy({key: "x", "name": "n"}, "system") == {"name": "n"}
    with pytest.raises(D.Refuse):
        D._refuse_withheld({"a": [{key: "x"}]}, "system")


def test_configuration_value_is_withheld_in_its_module():
    assert GO.withheld("value", "configurations") and not GO.withheld("value", "service")
    assert D._tidy({"id": 1, "value": "v"}, "Configurations") == {"id": 1}
    for rs, spec in GO.FIELDS.items():
        if rs.startswith("ConfigurationType") and "Value" in rs:
            assert "value" not in spec.split()


def test_setting_value_hidden_when_description_or_id_is_sensitive():
    assert D._tidy({"id": 1, "description": "SMTP Password", "value": "s3"}, "System") == {"id": 1, "description": "SMTP Password"}
    assert D._tidy({"id": "api_token", "value": "s3"}, "System") == {"id": "api_token"}
    assert D._tidy({"id": 2, "description": "Page size", "value": "50"}, "System") == {"id": 2, "description": "Page size", "value": "50"}
    assert "value" not in GO.FIELDS["SystemSetting"].split()


def test_rate_keys():
    kept = {"rateType": "a", "taxRate": 1, "levelOneRate": 2, "levelSixRate": 3}
    dropped = {"billingRate": 1, "rate": 2, "ratePerHour": 3, "overrideRate": 4, "timeRateFlag": True}
    assert D._tidy({**kept, **dropped, "id": 1}, "Finance") == {**kept, "id": 1}
    # what FIELDS offers is what answers return, and the other way round
    for rs, spec in GO.FIELDS.items():
        for n in spec.split():
            assert not GO.rate_like(n), (rs, n)
    for n in kept:
        assert not GO.rate_like(n)


def test_marketing_url_loses_its_query_string():
    out = D._tidy({"url": "https://x.example/p?token=1&a=2#f", "id": 1}, "Marketing")
    assert out == {"url": "https://x.example/p", "id": 1}
    assert D._tidy({"url": "https://x.example/p?a=1"}, "Service") == {"url": "https://x.example/p?a=1"}
    for rs in ("FormSubmitted", "LinkClicked"):
        assert "url" not in GO.FIELDS[rs].split()


def test_side_effect_keys_match_rows():
    rows = {(r["method"], r["path"]) for r in GO.OPS}
    assert [k for k in D.SIDE_EFFECTS if k not in rows] == []
    by = {(r["method"], r["path"]): r for r in GO.OPS}
    assert "cancellation" in D._side_effect(by[("DELETE", "/schedule/entries/{id}")])
    assert "notif" in D._side_effect(by[("PUT", "/service/tickets/{parentId}/notes/{id}")]).lower()
    tools = {n: d for n, _f, d, _a, _m in D.build_tools(Settings(), served=ALL)}
    assert "cancellation" in tools["cw_schedule_delete"]
    assert "notifyResource" in D.describe(TABLE, "cw_schedule_delete", "entries", {"id": 1})


def _row(wire="flag", typ="boolean"):
    return {"params": [{"wire": wire, "loc": "query", "type": typ, "enum": None}]}


@pytest.mark.parametrize("v,out", [(True, "true"), (False, "false"), ("true", "true"), ("FALSE", "false")])
def test_boolean_query_params_accept_bool_and_true_false(v, out):
    assert D._check_extra_query(_row(), {"flag": v}) == {"flag": out}


@pytest.mark.parametrize("v", ["yes", 1, 0, "1", "", None, [], {}])
def test_boolean_query_params_refuse_anything_else(v):
    with pytest.raises(D.Refuse):
        D._check_extra_query(_row(), {"flag": v})


def test_trailing_slash_rows_send_the_spec_path(creds):
    row = next(r for r in GO.OPS if r["sp"] == "/project/projectTemplates/" and r["kind"] == "list")
    assert D.fill_path(row, {}) == "/project/projectTemplates/"
    assert not [r for r in GO.OPS if r["kind"] in ("get", "update") and D.fill_path(r, {"id": 1, "parent_id": 1, "grandparent_id": 1,
                "path_args": {p["wire"]: 1 for p in r["params"] if p["loc"] == "path" and p["wire"] not in D._ID_WIRE}}).endswith("/")]


def test_unknown_size_download_says_at_least(creds):
    cap = D.DOWNLOAD_MAX_BYTES

    async def chunks():
        for _ in range(3):
            yield b"C" * cap

    mcp = serve(lambda r: httpx.Response(200, content=chunks(), headers={"content-type": "application/pdf"}))
    res = run(mcp, "cw_system_download", entity="documents/download", id=9)
    assert res["truncated"] is True and "at least" in res["note"] and res["size_bytes"] == "unknown"
    assert f"at least {cap}" in res["note"] or f"at least {2 * cap}" in res["note"] or f"at least {3 * cap}" in res["note"]
