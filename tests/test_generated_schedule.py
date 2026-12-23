"""ConnectWise schedule module through the real dispatcher over a fake upstream (httpx.MockTransport)."""
MODULE = "schedule"
LIST_ENTITY = "calendars"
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


# ---- (a) schedule specifics -----------------------------------------------------------------------------------------


def test_tool_set(env):
    assert env.names == {f"cw_schedule_{k}" for k in ("list", "get", "count", "create", "update", "replace", "delete", "action")}


@pytest.mark.parametrize("variant", ["holidaylists/info", "holidayLists/info", "HOLIDAYLISTS/INFO", "/holidayLists/info/"])
def test_holiday_lists_info_case_variants_resolve(env, variant):
    env.handler = lambda r: ok([])
    res = env.call("cw_schedule_list", entity=variant)
    assert "error" not in res, res
    assert env.seen[0].url.path == PREFIX + "/schedule/holidaylists/info"


@pytest.mark.parametrize("variant", ["holidaylists", "holidayLists", "HolidayLists"])
def test_holiday_lists_case_variants_resolve(env, variant):
    env.handler = lambda r: ok([])
    assert "error" not in env.call("cw_schedule_list", entity=variant)
    assert env.seen[0].url.path == PREFIX + "/schedule/holidayLists"


def test_holiday_lists_info_get_and_children(env):
    env.handler = lambda r: ok({"id": 1})
    env.call("cw_schedule_get", entity="holidayLists/info", id=7)
    env.call("cw_schedule_get", entity="holidaylists/holidays/info", parent_id=8, id=7)
    env.handler = lambda r: ok([])
    env.call("cw_schedule_list", entity="holidayLists/holidays/info", parent_id=8)
    env.call("cw_schedule_list", entity="holidayLists/holidays", parent_id=8)
    assert [r.url.path for r in env.seen] == [PREFIX + p for p in (
        "/schedule/holidaylists/7/info", "/schedule/holidaylists/8/holidays/7/info",
        "/schedule/holidaylists/8/holidays/info", "/schedule/holidayLists/8/holidays")]


USAGE_ALIAS = [("calendars/usages", "/schedule/calendars/8/usages"), ("calendars/usages/list", "/schedule/calendars/8/usages/list"),
               ("holidayLists/usages", "/schedule/holidayLists/8/usages"), ("holidayLists/usages/list", "/schedule/holidayLists/8/usages/list"),
               ("types/usages", "/schedule/types/8/usages"), ("types/usages/list", "/schedule/types/8/usages/list")]


@pytest.mark.parametrize("entity,path", USAGE_ALIAS)
def test_id_as_parent_usage_rows_accept_parent_id_and_id(env, entity, path):
    env.handler = lambda r: ok([])
    for kw in ({"parent_id": 8}, {"id": 8}):
        env.seen.clear()
        res = env.call("cw_schedule_list", entity=entity, **kw)
        assert "error" not in res, (kw, res)
        assert env.seen[0].url.path == PREFIX + path


def test_covered_rows_stay_with_the_old_tools(env):
    ents = {(r["kind"], r["entity"]) for r in ROWS}
    for kind, entity in (("list", "entries"), ("create", "entries"), ("update", "entries"), ("list", "statuses"), ("list", "types")):
        assert (kind, entity) not in ents
        res = env.call(f"cw_schedule_{kind}", entity=entity, **({"id": 1, "body": [{"op": "replace", "path": "/a", "value": 1}]} if kind == "update" else {"body": {"a": 1}} if kind == "create" else {}))
        assert err(res)["code"] == "invalid_argument"
    assert env.seen == []


def test_entries_details_nested(env):
    env.handler = lambda r: ok([])
    env.call("cw_schedule_list", entity="entries/details", parent_id=4)
    env.handler = lambda r: ok({"id": 2})
    env.call("cw_schedule_get", entity="entries/details", parent_id=4, id=2)
    assert [r.url.path for r in env.seen] == [PREFIX + "/schedule/entries/4/details", PREFIX + "/schedule/entries/4/details/2"]


# ---- (b) withheld fields -----------------------------------------------------------------------------------------------

ENTRY = {"id": 7, "name": "Visit", "member": {"id": 1, "identifier": "jd", "name": "J D", "dailyCapacity": 8},
         "dateStart": "2026-01-01T00:00:00Z", "notifyResource": True, "mobileGuid": "guid-SECRET-1", "customFields": [{"id": 1, "value": "cf-SECRET"}],
         "userDefinedFields": {"a": "cf-SECRET"}, "hourlyRate": 99, "nested": {"mobileGuid": "guid-SECRET-1"}}


def clean(text):
    for bad in ("mobileGuid", "guid-SECRET", "cf-SECRET", "customFields", "userDefinedFields", "hourlyRate"):
        assert bad not in text, bad
    return text


@pytest.mark.parametrize("field", ["mobileGuid", "MOBILEGUID", "customFields", "userDefinedFields", "hourlyRate"])
def test_entry_withheld_refused_everywhere(env, field):
    env.handler = lambda r: ok(ENTRY)
    for name, args in (
        ("cw_schedule_get", {"entity": "entries", "id": 7, "fields": f"id,{field}"}),
        ("cw_schedule_count", {"entity": "entries", "conditions": f'{field} = "guid-SECRET-1"'}),
        ("cw_schedule_count", {"entity": "entries", "conditions": f'id > 1 and ({field} like "g%")'}),
        ("cw_schedule_list", {"entity": "details", "conditions": f"{field} = 1"}),
        ("cw_schedule_list", {"entity": "details", "orderBy": f"{field} desc"}),
        ("cw_schedule_list", {"entity": "details", "fields": field}),
        ("cw_schedule_list", {"entity": "entries/details", "parent_id": 3, "conditions": f"{field} = 1"}),
        ("cw_schedule_list", {"entity": "calendars", "query": {"customFieldConditions": f'caption="{field}"'}}),
    ):
        assert err(env.call(name, **args))["code"] == "invalid_argument", (name, args)
    assert env.seen == []


def test_entry_answers_drop_withheld_keys_for_reads_and_writes(env):
    env.handler = lambda r: ok(ENTRY)
    text = clean(env.raw("cw_schedule_get", entity="entries", id=7))
    assert '"notifyResource":true' in text and '"dailyCapacity":8' in text
    clean(env.raw("cw_schedule_replace", entity="entries", id=7, body={"name": "x", "notifyResource": True}))
    env.handler = lambda r: ok([ENTRY])
    clean(env.raw("cw_schedule_list", entity="details"))
    clean(env.raw("cw_schedule_list", entity="entries/details", parent_id=7))


def test_entry_describe_lists_no_withheld_field(env):
    for kind, kw in (("get", {"id": 7}), ("count", {})):
        data = json.loads(env.raw(f"cw_schedule_{kind}", entity="entries", describe=True, **kw))
        rows = data["variants"] if "variants" in data else [data]
        for d in rows:
            assert "mobileGuid" not in d.get("fields", []) and "customFields" not in d.get("fields", [])
            assert "id" in d["fields"]
    assert env.seen == []


def test_schedule_member_data_is_only_the_reference(env):
    env.handler = lambda r: ok({"id": 1, "member": {"id": 1, "identifier": "jd", "name": "J D", "dailyCapacity": 8,
                                                   "homeEmail": "h@x", "birthDay": "2000", "hourlyCost": 5}})
    text = env.raw("cw_schedule_get", entity="entries", id=1)
    assert "h@x" not in text and "birthDay" not in text and "hourlyCost" not in text


# ---- (c) schedule write-once specifics ------------------------------------------------------------------------------


@pytest.mark.parametrize("notify,tail", [(None, ""), ("true", "/true"), ("false", "/false"), (True, "/true"), (False, "/false")])
def test_entry_delete_with_and_without_notify_resource(env, notify, tail):
    env.handler = lambda r: httpx.Response(204)
    kw = {} if notify is None else {"path_args": {"notifyResource": notify}}
    res = env.call("cw_schedule_delete", entity="entries", id=7, **kw)
    if "error" in res:
        # a boolean may be refused, but never turned into a wrong path
        assert isinstance(notify, bool) and env.seen == []
        return
    assert res == {"ok": True} and len(env.seen) == 1
    assert env.seen[0].method == "DELETE" and env.seen[0].url.path == PREFIX + "/schedule/entries/7" + tail


@pytest.mark.parametrize("notify", ["true", "false", None])
def test_entry_delete_unclear_outcome_sent_once(env, notify):
    kw = {} if notify is None else {"path_args": {"notifyResource": notify}}
    for make in UNCLEAR_REPLIES.values():
        env.seen.clear()
        env.handler = make
        e = err(env.call("cw_schedule_delete", entity="entries", id=7, **kw))
        assert len(env.seen) == 1 and e["retryable"] is False and "may already have been carried out" in e["message"]
        assert env.seen[0].url.host == "cw.example.com"


@pytest.mark.parametrize("bad", ["", "..", ".", "a/b", "true?x=1", "true#", "a\nb", "tr%2fue", "x" * 300, ["true"], {"a": 1}])
def test_entry_delete_notify_resource_cannot_change_the_path(env, bad):
    res = env.call("cw_schedule_delete", entity="entries", id=7, path_args={"notifyResource": bad})
    assert err(res)["code"] == "invalid_argument" and env.seen == []


def test_entry_delete_unknown_path_arg_or_missing_one_is_refused(env):
    assert err(env.call("cw_schedule_delete", entity="entries", id=7, path_args={"other": "x"}))["code"] == "invalid_argument"
    assert err(env.call("cw_schedule_delete", entity="entries", path_args={"notifyResource": "true"}))["code"] == "invalid_argument"
    assert env.seen == []


def test_entry_delete_is_described_with_its_notification(env):
    text = env.raw("cw_schedule_delete", entity="entries", describe=True, id=7).lower()
    assert "notifyresource" in text
    desc = next(t.description for t in env.mcp._tool_manager.list_tools() if t.name == "cw_schedule_delete").lower()
    assert any(w in desc + text.replace("notifyresource", "") for w in ("cancel", "email", "mail", "notified", "notification"))


def test_entry_replace_passes_notification_flags_through_once(env):
    body = {"name": "Visit", "notifyResource": True, "reminder": {"id": 2}, "meetingFlag": True}
    env.handler = lambda r: ok({"id": 7, **body})
    res = env.call("cw_schedule_replace", entity="entries", id=7, body=body)
    assert res["notifyResource"] is True and len(env.seen) == 1
    assert json.loads(env.seen[0].content) == body and env.seen[0].method == "PUT"


def test_entry_replace_unclear_outcome_says_check_first(env):
    env.handler = lambda r: httpx.ReadTimeout("slow")
    e = err(env.call("cw_schedule_replace", entity="entries", id=7, body={"notifyResource": True}))
    assert len(env.seen) == 1 and e["retryable"] is False and "may already have been carried out" in e["message"]


def test_colors_reset_is_a_post_without_body_sent_once(env):
    env.handler = lambda r: ok([{"id": 1, "name": "c"}])
    res = env.call("cw_schedule_action", entity="colors/reset")
    assert "error" not in res and len(env.seen) == 1
    assert env.seen[0].method == "POST" and env.seen[0].url.path == PREFIX + "/schedule/colors/reset" and not env.seen[0].content
    assert err(env.call("cw_schedule_action", entity="colors/reset", body={"x": 1}))["code"] == "invalid_argument"
    assert err(env.call("cw_schedule_action", entity="colors/reset", id=3))["code"] == "invalid_argument"
    assert len(env.seen) == 1


def test_colors_reset_failure_modes(env):
    for label, make in UNCLEAR_REPLIES.items():
        env.seen.clear()
        env.handler = make
        e = err(env.call("cw_schedule_action", entity="colors/reset"))
        assert len(env.seen) == 1 and "may already have been carried out" in e["message"], label
    env.seen.clear()
    env.handler = lambda r: httpx.Response(429)
    e = err(env.call("cw_schedule_action", entity="colors/reset"))
    assert len(env.seen) == 1 and e["retryable"] is True and "not carried out" in e["message"].lower()


def test_colors_clear_needs_an_id(env):
    env.handler = lambda r: ok({"id": 3})
    assert err(env.call("cw_schedule_action", entity="colors/clear"))["code"] == "invalid_argument"
    assert "error" not in env.call("cw_schedule_action", entity="colors/clear", id=3)
    assert env.seen[0].url.path == PREFIX + "/schedule/colors/3/clear"


def test_in_use_delete_shows_vendor_reason(env):
    env.handler = lambda r: httpx.Response(400, json={"code": "InvalidObject", "message": "Type is in use by 3 entries"})
    e = err(env.call("cw_schedule_delete", entity="types", id=3))
    assert "in use by 3 entries" in e["message"] and e["retryable"] is False and len(env.seen) == 1


def test_calendar_copy_is_an_action_sent_once(env):
    env.handler = lambda r: ok({"id": 9, "name": "copy"})
    res = env.call("cw_schedule_action", entity="calendars/copy", id=3)
    assert res.get("id") == 9, res
    assert env.seen[0].method == "POST" and env.seen[0].url.path == PREFIX + "/schedule/calendars/3/copy"
    assert err(env.call("cw_schedule_action", entity="calendars/copy", id=3, body={"name": "x"}))["code"] == "invalid_argument"
    assert len(env.seen) == 1
