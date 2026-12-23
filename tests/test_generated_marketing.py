"""ConnectWise marketing module through the real dispatcher over a fake upstream (httpx.MockTransport)."""
MODULE = "marketing"
LIST_ENTITY = "campaigns"
import asyncio
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from connectwise_manage_mcp.config import Settings
from connectwise_manage_mcp.tools import generated_dispatch as D
from connectwise_manage_mcp.tools import generated_ops as GO

ROWS = [r for r in GO.OPS if r["module"].lower() == MODULE]
pytestmark = [pytest.mark.skipif(not ROWS, reason="no generated rows"), pytest.mark.usefixtures("creds")]

ALL = ("read", "restricted_read", "write", "high_risk")
PREFIX = "/v4_6_release/apis/3.0"
READ_KINDS = ("list", "get", "count")


class Env:
    """A registered module tool set over a fake upstream. Set `handler(request) -> Response | Exception`."""

    def __init__(self, served):
        self.seen: list[httpx.Request] = []
        self.handler = lambda req: httpx.Response(200, json={})
        self.mcp = FastMCP("t")
        D.register(self.mcp, Settings(max_retries=2, call_budget_seconds=10), check_grant=lambda _n: True, ops=ROWS,
                   served=served, transport=httpx.MockTransport(self._serve))

    def _serve(self, req):
        self.seen.append(req)
        out = self.handler(req)
        if isinstance(out, Exception):
            raise out
        return out

    @property
    def names(self):
        return {t.name for t in self.mcp._tool_manager.list_tools()}

    def raw(self, name, **args):
        async def go():
            out = await self.mcp.call_tool(name, args)
            blocks = out[0] if isinstance(out, tuple) else out
            return blocks[0].text

        return asyncio.run(go())

    def call(self, name, **args):
        return json.loads(self.raw(name, **args))


@pytest.fixture
def env():
    return Env(ALL)


def ok(data, **kw):
    return httpx.Response(200, json=data, **kw)


def user_entity(row):
    e = row["entity"]
    return e[: -len("/count")] if row["kind"] == "count" and e.endswith("/count") else e


def expected_tool(row):
    return f"cw_{MODULE}_{row['kind']}" + ("_restricted" if row["cls"] == "restricted_read" else "")


def row_args(row):
    """Arguments derived from the path text alone (distinct ids, so a swap shows)."""
    a = {}
    p = row["path"]
    if "{id}" in p:
        a["id"] = 7
    if "{parentId}" in p:
        a["parent_id"] = 8
    if "{grandparentId}" in p:
        a["grandparent_id"] = 9
    if "{notifyResource}" in p:
        a["path_args"] = {"notifyResource": "true"}
    return a


def row_path(row):
    return (row["path"].replace("{id}", "7").replace("{parentId}", "8").replace("{grandparentId}", "9")
            .replace("{notifyResource}", "true"))


def row_body(row):
    b = row["body"]
    if not b:
        return None
    if row["kind"] == "update":
        return [{"op": "replace", "path": "/name", "value": "x"}]
    if (b.get("desc") or "").startswith("JSON array"):
        return [{"name": "x"}]
    return {"name": "x"}


def reply_for(row):
    if row["kind"] == "count":
        return ok({"count": 3})
    if row["kind"] in ("list", "search"):
        return ok([{"id": 1, "name": "a"}])
    return ok({"id": 1, "name": "a"})


def rows_of(kinds=None):
    return [r for r in ROWS if kinds is None or r["kind"] in kinds]


def rid(row):
    return f"{row['method']} {row['path']}"


def err(res):
    assert set(res) == {"error"}, res
    return res["error"]


UNCLEAR_REPLIES = {
    "500": lambda r: httpx.Response(500, text="boom"),
    "502": lambda r: httpx.Response(502, text="bad gateway"),
    "503": lambda r: httpx.Response(503, text="down"),
    "408": lambda r: httpx.Response(408, text="slow"),
    "read timeout": lambda r: httpx.ReadTimeout("t"),
    "dropped": lambda r: httpx.RemoteProtocolError("closed"),
    "302": lambda r: httpx.Response(302, headers={"location": "https://evil.example/x"}),
    "301": lambda r: httpx.Response(301, headers={"location": "https://evil.example/x"}),
    "empty 200": lambda r: httpx.Response(200, content=b""),
    "null 200": lambda r: httpx.Response(200, text="null"),
}


def check_write_once_matrix(env, row):
    """One request per outcome; unclear outcomes say 'may already have been carried out' and are not retryable."""
    name, args = expected_tool(row), {"entity": user_entity(row), **row_args(row)}
    body = row_body(row)
    if body is not None:
        args["body"] = body
    for label, make in UNCLEAR_REPLIES.items():
        env.seen.clear()
        env.handler = make
        e = err(env.call(name, **args))
        assert len(env.seen) == 1, (label, len(env.seen))
        assert env.seen[0].url.host == "cw.example.com", label
        assert e["retryable"] is False, label
        assert "may already have been carried out" in e["message"], (label, e["message"])
    env.seen.clear()
    env.handler = lambda r: httpx.Response(429, text="slow down")
    e = err(env.call(name, **args))
    assert len(env.seen) == 1
    assert e["code"] == "rate_limited" and e["retryable"] is True
    assert "not carried out" in e["message"].lower() and "may already" not in e["message"]
    env.seen.clear()
    env.handler = lambda r: httpx.Response(400, json={"code": "InvalidObject", "message": "Name already exists"})
    e = err(env.call(name, **args))
    assert len(env.seen) == 1
    assert e["retryable"] is False and "Name already exists" in e["message"] and "may already" not in e["message"]
    env.seen.clear()
    env.handler = lambda r: httpx.Response(204)
    assert env.call(name, **args) == {"ok": True} and len(env.seen) == 1
    env.handler = lambda r: httpx.ConnectError("no route")
    env.seen.clear()
    e = err(env.call(name, **args))
    assert e["retryable"] is False and "may already" not in e["message"] and "Nothing was sent" in e["message"]


# ---- (a) every (kind, entity, id set) reaches its row -------------------------------------------------------------


@pytest.mark.parametrize("row", ROWS, ids=rid)
def test_every_row_resolves_to_its_path(env, row):
    env.handler = lambda r: reply_for(row)
    args = {"entity": user_entity(row), **row_args(row)}
    if row_body(row) is not None:
        args["body"] = row_body(row)
    res = env.call(expected_tool(row), **args)
    assert "error" not in res, res
    assert len(env.seen) == 1
    req = env.seen[0]
    assert req.method == row["method"]
    assert req.url.path == PREFIX + row_path(row)


def test_distinct_kind_entity_keys_are_unique_per_id_set():
    keys = {}
    for r in ROWS:
        ids = tuple(sorted(D._row_ids(r)[0])) + tuple(sorted(D._row_ids(r)[1]))
        k = (expected_tool(r), user_entity(r).lower(), ids)
        assert k not in keys, (rid(r), rid(keys[k]))
        keys[k] = r


def test_entity_matching_ignores_case_slashes_and_space(env):
    env.handler = lambda r: ok([])
    base = user_entity(next(r for r in ROWS if r["kind"] == "list" and not row_args(r)))
    for variant in (base.upper(), base.lower(), "/" + base + "/", " " + base + " "):
        env.seen.clear()
        res = env.call(f"cw_{MODULE}_list", entity=variant)
        assert "error" not in res, (variant, res)
        assert env.seen[0].url.path.lower() == (PREFIX + "/" + MODULE + "/" + base).lower()


@pytest.mark.parametrize("bad", ["", "nope", "../system/members", "calendars/../x", "a//b", "a?b=1", "a%2fb", "x" * 300,
                                 "tickets", None])
def test_unknown_or_hostile_entity_refused_without_request(env, bad):
    env.handler = lambda r: ok([])
    res = env.call(f"cw_{MODULE}_list", entity=bad) if bad is not None else env.call(f"cw_{MODULE}_list")
    assert err(res)["code"] == "invalid_argument"
    assert env.seen == []


@pytest.mark.parametrize("bad", [0, -1, "7x", "7/../8", 1.5, True, [7], {"a": 1}, "", 2**70])
def test_bad_ids_refused_without_request(env, bad):
    row = next((r for r in ROWS if r["kind"] == "get" and list(row_args(r)) == ["id"]), None)
    if row is None:
        pytest.skip("no get row with a single id")
    res = env.call(f"cw_{MODULE}_get", entity=user_entity(row), id=bad)
    assert err(res)["code"] == "invalid_argument"
    assert env.seen == []


def test_wrong_id_set_refused_with_hint(env):
    row = next((r for r in ROWS if r["kind"] == "get" and list(row_args(r)) == ["id"]), None)
    if row is None:
        pytest.skip("no get row with a single id")
    for a in ({"id": 7, "parent_id": 3}, {"id": 7, "grandparent_id": 3}, {}):
        e = err(env.call(f"cw_{MODULE}_get", entity=user_entity(row), **a))
        assert e["code"] == "invalid_argument" and ("needs" in e["message"] or "does not take" in e["message"])
    assert env.seen == []


def test_read_tools_refuse_unknown_query_parameters(env):
    row = next(r for r in ROWS if r["kind"] == "list" and not row_args(r))
    e = err(env.call(f"cw_{MODULE}_list", entity=user_entity(row), query={"nope": 1}))
    assert e["code"] == "invalid_argument"
    assert env.seen == []


# ---- (c) write-once matrix ------------------------------------------------------------------------------------------

WRITES = rows_of(kinds=("create", "update", "replace", "delete", "action"))


@pytest.mark.parametrize("row", WRITES, ids=rid)
def test_write_once_matrix(env, row):
    check_write_once_matrix(env, row)


@pytest.mark.parametrize("row", WRITES, ids=rid)
def test_write_sends_body_unchanged_once(env, row):
    env.handler = lambda r: ok({"id": 5, "name": "x"})
    args = {"entity": user_entity(row), **row_args(row)}
    body = row_body(row)
    if body is not None:
        args["body"] = body
    res = env.call(expected_tool(row), **args)
    assert "error" not in res, res
    assert len(env.seen) == 1
    req = env.seen[0]
    assert req.method == row["method"] and req.url.path == PREFIX + row_path(row)
    assert (json.loads(req.content) if req.content else None) == body


def test_write_tools_refuse_wrong_body_shape(env):
    rows = rows_of(kinds=("update",))
    if rows:
        r = rows[0]
        for bad in ({"name": "x"}, [], [{"op": "move", "path": "/a", "value": 1}], [{"op": "replace", "path": "/a"}], "x", None):
            kw = {"entity": user_entity(r), **row_args(r)}
            if bad is not None:
                kw["body"] = bad
            assert err(env.call(f"cw_{MODULE}_update", **kw))["code"] == "invalid_argument", bad
    rows = [r for r in rows_of(kinds=("create",)) if r["body"] and r["body"].get("req")]
    if rows:
        r = rows[0]
        for bad in ([1], "x", 5):
            kw = {"entity": user_entity(r), **row_args(r), "body": bad}
            assert err(env.call(f"cw_{MODULE}_create", **kw))["code"] == "invalid_argument", bad
        assert err(env.call(f"cw_{MODULE}_create", entity=user_entity(r), **row_args(r)))["code"] == "invalid_argument"
    assert env.seen == []


def test_replace_and_delete_need_an_id(env):
    for kind in ("replace", "delete"):
        r = next((r for r in rows_of(kinds=(kind,)) if list(row_args(r)) == ["id"]), None)
        if r is None:
            pytest.skip("no write rows")
        kw = {"entity": user_entity(r)}
        if r["body"]:
            kw["body"] = row_body(r)
        assert err(env.call(f"cw_{MODULE}_{kind}", **kw))["code"] == "invalid_argument"
    assert env.seen == []


# ---- (d) not registered / not served -----------------------------------------------------------------------------


def test_default_served_classes_register_reads_only():
    e = Env(("read",))
    assert e.names == {f"cw_{MODULE}_{k}" for k in READ_KINDS if any(r["kind"] == k and r["cls"] == "read" for r in ROWS)}


def test_withholding_grant_is_unauthorized():
    mcp = FastMCP("t")
    D.register(mcp, Settings(), check_grant=lambda _n: False, ops=ROWS, served=ALL)
    name = sorted(t.name for t in mcp._tool_manager.list_tools())[0]
    out = asyncio.run(mcp.call_tool(name, {"entity": "x"}))
    blocks = out[0] if isinstance(out, tuple) else out
    assert json.loads(blocks[0].text)["error"]["code"] == "unauthorized"


def test_no_credentials_means_no_request():
    from connectwise_manage_mcp import credentials

    token = credentials._current.set(None)
    try:
        e = Env(ALL)
        res = e.call(f"cw_{MODULE}_list", entity=LIST_ENTITY)
        assert err(res)["code"] == "not_configured" and e.seen == []
    finally:
        credentials._current.reset(token)


# ---- (e) paging text -------------------------------------------------------------------------------------------------


def listed(env, n, link=None, **args):
    env.seen.clear()
    env.handler = lambda r: ok([{"id": i, "name": f"n{i}"} for i in range(1, n + 1)], headers={"link": link} if link else {})
    return env.call(f"cw_{MODULE}_list", entity=LIST_ENTITY, **args)


def q(env):
    return dict(env.seen[-1].url.params)


NEXT = '<https://cw.example.com/x?page=2>; rel="next"'


def test_paging_next_link_gives_next_page_text(env):
    res = listed(env, 25, NEXT)
    assert res["has_more"] is True and res["page"] == 1 and res["count"] == 25
    assert "page=2" in res["next"] and "pageSize=25" in res["next"]
    assert q(env)["page"] == "1" and q(env)["pageSize"] == "25"


def test_paging_explicit_page_and_size(env):
    res = listed(env, 10, NEXT, page=3, pageSize=10)
    assert "page=4" in res["next"] and "pageSize=10" in res["next"] and q(env)["page"] == "3"


def test_paging_last_page_has_no_next(env):
    res = listed(env, 3, '<https://cw.example.com/x?page=1>; rel="prev"')
    assert res["has_more"] is False and "next" not in res
    res = listed(env, 3)
    assert res["has_more"] is False and "next" not in res


def test_paging_full_page_without_link_header_still_offers_next(env):
    res = listed(env, 25)
    assert res["has_more"] is True and "page=2" in res["next"]


def test_paging_full_page_with_only_prev_link_is_the_end(env):
    res = listed(env, 25, '<https://cw.example.com/x?page=1>; rel="prev"')
    assert res["has_more"] is False


def test_paging_page_size_is_capped(env):
    listed(env, 1, pageSize=500)
    assert q(env)["pageSize"] == "50"


@pytest.mark.parametrize("kw", [{"page": 0}, {"page": -1}, {"page": "abc"}, {"pageSize": 0}, {"pageSize": "x"}, {"page": True},
                                {"pageId": 0}, {"pageId": "1;drop"}])
def test_paging_bad_values_refused(env, kw):
    res = listed(env, 1, **kw)
    assert err(res)["code"] == "invalid_argument" and env.seen == []


def test_paging_cursor_text(env):
    res = listed(env, 3, '<https://cw.example.com/x?pageId=3>; rel="next"', pageId=40, pageSize=3)
    assert q(env)["pageId"] == "40" and "page" not in q(env)
    assert res["has_more"] is True and "pageId=3" in res["next"] and "pageSize=3" in res["next"]
    assert res["page_id"] == 40


def test_paging_size_cut_says_how_to_continue(env):
    big = "x" * 1500
    env.handler = lambda r: ok([{"id": i, "name": big} for i in range(1, 51)], headers={"link": NEXT})
    res = env.call(f"cw_{MODULE}_list", entity=LIST_ENTITY, pageSize=50)
    assert res["truncated"] is True and res["has_more"] is True and res["count"] < 50
    assert len(res["items"]) == res["count"]
    assert f"pageSize={res['count']}" in res["next"] and "page=2" in res["next"]
    assert str(res["count"]) in res["note"]
    assert 50 % res["count"] == 0


def test_paging_empty_and_204(env):
    env.handler = lambda r: httpx.Response(204)
    assert env.call(f"cw_{MODULE}_list", entity=LIST_ENTITY) == {"items": [], "count": 0, "has_more": False}
    env.handler = lambda r: ok([])
    res = env.call(f"cw_{MODULE}_list", entity=LIST_ENTITY)
    assert res["count"] == 0 and res["has_more"] is False


def test_read_errors_are_plain(env):
    env.handler = lambda r: httpx.Response(404, json={"code": "NotFound", "message": "Gone"})
    assert err(env.call(f"cw_{MODULE}_list", entity=LIST_ENTITY))["code"] == "not_found"
    env.handler = lambda r: httpx.Response(302, headers={"location": "https://evil.example/"})
    assert "not followed" in err(env.call(f"cw_{MODULE}_list", entity=LIST_ENTITY))["message"]
    assert all(r.url.host == "cw.example.com" for r in env.seen)


# ---- (a) marketing specifics ----------------------------------------------------------------------------------------

PARENT_ALIAS = [("campaigns/activities", "list", "/marketing/campaigns/8/activities"),
                ("campaigns/activities", "count", "/marketing/campaigns/8/activities/count"),
                ("campaigns/opportunities", "list", "/marketing/campaigns/8/opportunities"),
                ("campaigns/opportunities", "count", "/marketing/campaigns/8/opportunities/count"),
                ("groups/usages", "list", "/marketing/groups/8/usages"),
                ("groups/usages/list", "list", "/marketing/groups/8/usages/list")]


@pytest.mark.parametrize("entity,kind,path", PARENT_ALIAS)
def test_id_as_parent_rows_accept_parent_id(env, entity, kind, path):
    env.handler = lambda r: ok({"count": 1} if kind == "count" else [])
    res = env.call(f"cw_marketing_{kind}", entity=entity, parent_id=8)
    assert "error" not in res, res
    assert env.seen[0].url.path == PREFIX + path


@pytest.mark.parametrize("entity,kind,path", PARENT_ALIAS)
def test_id_as_parent_rows_still_accept_id(env, entity, kind, path):
    env.handler = lambda r: ok({"count": 1} if kind == "count" else [])
    res = env.call(f"cw_marketing_{kind}", entity=entity, id=8)
    assert "error" not in res, res
    assert env.seen[0].url.path == PREFIX + path


def test_id_and_parent_id_together_are_refused(env):
    res = env.call("cw_marketing_list", entity="campaigns/activities", id=1, parent_id=2)
    assert err(res)["code"] == "invalid_argument" and env.seen == []


def test_info_rows_get_by_id_and_list_by_no_id(env):
    env.handler = lambda r: ok([])
    env.call("cw_marketing_list", entity="campaigns/types/info")
    env.call("cw_marketing_list", entity="groups/info")
    env.handler = lambda r: ok({"id": 7})
    env.call("cw_marketing_get", entity="campaigns/types/info", id=7)
    env.call("cw_marketing_get", entity="groups/info", id=7)
    assert [r.url.path for r in env.seen] == [PREFIX + p for p in (
        "/marketing/campaigns/types/info", "/marketing/groups/info",
        "/marketing/campaigns/types/7/info", "/marketing/groups/7/info")]


def test_campaign_sub_types_two_entities_do_not_mix(env):
    env.handler = lambda r: ok([])
    env.call("cw_marketing_list", entity="campaigns/subTypes")
    env.call("cw_marketing_list", entity="campaigns/types/subTypes", parent_id=3)
    assert [r.url.path for r in env.seen] == [PREFIX + "/marketing/campaigns/subTypes", PREFIX + "/marketing/campaigns/types/3/subTypes"]


def test_eleven_deletes_only_through_delete_tool(env):
    deletes = [r for r in ROWS if r["method"] == "DELETE"]
    assert len(deletes) == 11 and {tool for tool in map(expected_tool, deletes)} == {"cw_marketing_delete"}
    assert not [n for n in env.names if "restricted" in n or n.endswith("high_risk")]
    assert all(r["cls"] != "restricted_read" for r in ROWS)


def test_tool_set_has_no_search_action_upload_download(env):
    assert env.names == {f"cw_marketing_{k}" for k in ("list", "get", "count", "create", "update", "replace", "delete")}


# ---- (b) withheld fields --------------------------------------------------------------------------------------------

CAMPAIGN_WITHHELD = ["budgetCost", "actualCost", "budgetGrossMargin", "actualGrossMargin", "budgetROI", "actualROI"]
TRACKING_WITHHELD = ["queryString"]
TRACKED = ["campaigns/formsSubmitted", "campaigns/linksClicked"]
SENTINEL = 918273.5

CAMPAIGN_RECORD = {
    "id": 7, "name": "Spring", "status": {"id": 1, "name": "Open"}, "impressions": 100, "budgetRevenue": 5000,
    "actualRevenue": 4000, "emailsSent": 40, "notes": "n",
    **{k: SENTINEL for k in CAMPAIGN_WITHHELD},
    "customFields": [{"id": 1, "value": "secret-cf"}],
    "nested": {"budgetCost": SENTINEL, "actualROI": SENTINEL},
}


def assert_clean(text, names):
    for n in names:
        assert n not in text, n
    assert "918273" not in text and "secret-cf" not in text and "customFields" not in text


def places(field):
    yield "cw_marketing_list", {"entity": "campaigns", "conditions": f"{field} > 1"}
    yield "cw_marketing_list", {"entity": "campaigns", "conditions": f"id > 1 and ({field} < 5 or id = 3)"}
    yield "cw_marketing_list", {"entity": "campaigns", "orderBy": f"{field} desc"}
    yield "cw_marketing_list", {"entity": "campaigns", "orderBy": f"id, {field}"}
    yield "cw_marketing_list", {"entity": "campaigns", "fields": f"id,{field}"}
    yield "cw_marketing_get", {"entity": "campaigns", "id": 7, "fields": f"name,{field}"}
    yield "cw_marketing_count", {"entity": "campaigns", "conditions": f"{field} > 1"}
    yield "cw_marketing_count", {"entity": "campaigns", "conditions": f"name = \"x\" and {field.upper()} > 1"}
    yield "cw_marketing_list", {"entity": "campaigns", "query": {"childConditions": f"{field} > 1"}}
    yield "cw_marketing_list", {"entity": "campaigns", "query": {"customFieldConditions": f"caption = \"{field}\""}}


@pytest.mark.parametrize("field", CAMPAIGN_WITHHELD)
def test_campaign_cost_and_roi_refused_everywhere(env, field):
    env.handler = lambda r: ok([CAMPAIGN_RECORD])
    for name, args in places(field):
        res = env.call(name, **args)
        assert err(res)["code"] == "invalid_argument", (name, args, res)
    assert env.seen == []


@pytest.mark.parametrize("field", CAMPAIGN_WITHHELD + ["customFields", "userDefinedFields"])
def test_campaign_withheld_not_in_describe_listing(env, field):
    for kind in ("list", "get", "count"):
        kw = {"id": 7} if kind == "get" else {}
        text = env.raw(f"cw_marketing_{kind}", entity="campaigns", describe=True, **kw)
        assert f'"{field}"' not in text and field not in json.loads(text).get("fields", [])
    assert env.seen == []


def test_campaign_values_in_quotes_are_just_values(env):
    env.handler = lambda r: ok([])
    res = env.call("cw_marketing_list", entity="campaigns", conditions='name = "budgetCost" and notes like "actualROI%"')
    assert "error" not in res
    assert dict(env.seen[0].url.params)["conditions"].count("budgetCost") == 1


def test_campaign_answers_never_carry_withheld_fields(env):
    env.handler = lambda r: ok([CAMPAIGN_RECORD])
    text = env.raw("cw_marketing_list", entity="campaigns")
    assert_clean(text, CAMPAIGN_WITHHELD)
    assert '"budgetRevenue":5000' in text and '"impressions":100' in text
    env.handler = lambda r: ok(CAMPAIGN_RECORD)
    assert_clean(env.raw("cw_marketing_get", entity="campaigns", id=7), CAMPAIGN_WITHHELD)
    assert_clean(env.raw("cw_marketing_create", entity="campaigns", body={"name": "x"}), CAMPAIGN_WITHHELD)
    assert_clean(env.raw("cw_marketing_replace", entity="campaigns", id=7, body={"name": "x"}), CAMPAIGN_WITHHELD)
    assert_clean(env.raw("cw_marketing_update", entity="campaigns", id=7, body=[{"op": "replace", "path": "/name", "value": "y"}]),
                 CAMPAIGN_WITHHELD)
    env.handler = lambda r: ok({"id": 1, "count": 3, "budgetCost": SENTINEL})
    assert_clean(env.raw("cw_marketing_count", entity="campaigns"), CAMPAIGN_WITHHELD)


def test_campaign_allowed_query_reaches_upstream_once(env):
    env.handler = lambda r: ok([])
    env.call("cw_marketing_list", entity="campaigns", conditions="budgetRevenue > 10", orderBy="name asc", fields="id,name")
    p = dict(env.seen[0].url.params)
    assert p["conditions"] == "budgetRevenue > 10" and p["orderBy"] == "name asc" and p["fields"] == "id,name"


@pytest.mark.parametrize("entity", TRACKED)
def test_query_string_refused_everywhere(env, entity):
    kw = {"parent_id": 3}
    for args in ({"conditions": 'queryString like "%a@b.c%"'}, {"orderBy": "queryString"}, {"fields": "id,queryString"},
                 {"conditions": "QUERYSTRING = 1"}):
        res = env.call("cw_marketing_list", entity=entity, **kw, **args)
        assert err(res)["code"] == "invalid_argument", args
    assert err(env.call("cw_marketing_count", entity=entity, **kw, conditions='queryString = "x"'))["code"] == "invalid_argument"
    assert err(env.call("cw_marketing_get", entity=entity, id=1, **kw, fields="queryString"))["code"] == "invalid_argument"
    assert env.seen == []


@pytest.mark.parametrize("entity", TRACKED)
def test_query_string_never_returned(env, entity):
    rec = {"id": 1, "campaignId": 3, "contactId": 9, "url": "https://x.example/p", "queryString": "email=victim%40x.com"}
    env.handler = lambda r: ok([rec])
    text = env.raw("cw_marketing_list", entity=entity, parent_id=3)
    assert "queryString" not in text and "victim" not in text and '"contactId":9' in text
    env.handler = lambda r: ok(rec)
    text = env.raw("cw_marketing_get", entity=entity, parent_id=3, id=1)
    assert "queryString" not in text and "victim" not in text
    text = env.raw("cw_marketing_replace", entity=entity, parent_id=3, id=1, body={"url": "u"})
    assert "queryString" not in text and "victim" not in text


@pytest.mark.parametrize("entity", TRACKED)
def test_query_string_inside_url_is_not_returned(env, entity):
    rec = {"id": 1, "campaignId": 3, "contactId": 9, "url": "https://x.example/p?email=victim%40x.com&utm=1"}
    env.handler = lambda r: ok([rec])
    assert "victim" not in env.raw("cw_marketing_list", entity=entity, parent_id=3)


def test_contacts_group_records_keep_only_ids(env):
    env.handler = lambda r: ok([{"id": 1, "groupId": 2, "note": "n", "unsubscribeFlag": True, "mobileGuid": "g-1"}])
    text = env.raw("cw_marketing_list", entity="groups/contacts", parent_id=2)
    assert '"unsubscribeFlag":true' in text and "g-1" not in text


# ---- (c) write-once specifics --------------------------------------------------------------------------------------


def test_marketing_writes_are_one_request_with_no_retry_on_5xx(env):
    env.handler = lambda r: httpx.Response(503, text="x")
    for kind, kw in (("create", {"body": {"name": "n"}}), ("replace", {"id": 7, "body": {"name": "n"}}), ("delete", {"id": 7})):
        env.seen.clear()
        e = err(env.call(f"cw_marketing_{kind}", entity="campaigns", **kw))
        assert len(env.seen) == 1 and e["retryable"] is False


def test_nested_delete_names_both_ids(env):
    env.handler = lambda r: httpx.Response(204)
    assert env.call("cw_marketing_delete", entity="groups/contacts", parent_id=2, id=5) == {"ok": True}
    assert env.seen[0].method == "DELETE" and env.seen[0].url.path == PREFIX + "/marketing/groups/2/contacts/5"
    assert err(env.call("cw_marketing_delete", entity="groups/contacts", id=5))["code"] == "invalid_argument"
    assert len(env.seen) == 1


def test_not_found_on_delete_is_a_plain_refusal(env):
    env.handler = lambda r: httpx.Response(404, json={"code": "NotFound", "message": "Campaign 7 not found"})
    e = err(env.call("cw_marketing_delete", entity="campaigns", id=7))
    assert e["code"] == "not_found" and "may already" not in e["message"] and len(env.seen) == 1


def test_writing_a_withheld_field_never_echoes_it(env):
    """Refused up front, or sent but never echoed back (either keeps the value out of the answer)."""
    env.handler = lambda r: ok(CAMPAIGN_RECORD)
    for field in CAMPAIGN_WITHHELD:
        env.seen.clear()
        text = env.raw("cw_marketing_create", entity="campaigns", body={"name": "x", field: 5})
        assert "918273" not in text and '"budgetRevenue":5000' not in text.replace("budgetRevenue", "x") or "error" in json.loads(text)
        if "error" in json.loads(text):
            assert json.loads(text)["error"]["code"] == "invalid_argument" and env.seen == []
        else:
            assert_clean(text, CAMPAIGN_WITHHELD)
