"""ConnectWise configurations module (type metadata only) through the real dispatcher over a fake upstream."""
MODULE = "configurations"
LIST_ENTITY = "types/info"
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


# ---- (a)/(d) configurations specifics ---------------------------------------------------------------------------------

VALUES = "types/questions/values/info"
VALUE_REC = {"id": 3, "configurationType": {"id": 1, "name": "PC"}, "question": {"id": 2, "question": "Admin login"},
             "value": "hunter2-SECRET", "defaultFlag": False, "inactiveFlag": False}


def test_tool_set_in_full_and_default_serving(env):
    assert env.names == {"cw_configurations_list", "cw_configurations_get", "cw_configurations_count",
                         "cw_configurations_list_restricted"}
    assert Env(("read",)).names == {"cw_configurations_list", "cw_configurations_get", "cw_configurations_count"}


def test_only_info_entities_exist():
    ents = {r["entity"] for r in ROWS}
    assert ents == {"types/info", "types/info/count", "types/questions/info", "types/questions/info/count",
                    "types/questions/values/info", "types/questions/values/info/count"}


@pytest.mark.parametrize("entity", ["types", "types/questions", "types/questions/values", "types/questions/values/count",
                                    "questions", "values", "answers", "types/answers", "company/configurations", "configurations",
                                    "types/info/info"])
@pytest.mark.parametrize("tool", ["list", "get", "count", "list_restricted", "create", "update", "replace", "delete", "action"])
def test_classes_not_registered_are_unreachable(env, tool, entity):
    name = f"cw_configurations_{tool}"
    if name not in env.names:
        with pytest.raises(Exception):
            env.call(name, entity=entity)
    else:
        kw = {"parent_id": 2, "grandparent_id": 1, "id": 3} if tool == "get" else {}
        assert err(env.call(name, entity=entity, **kw))["code"] == "invalid_argument"
    assert env.seen == []


def test_restricted_tool_serves_only_the_values_list(env):
    assert err(env.call("cw_configurations_list_restricted", entity="types/info"))["code"] == "invalid_argument"
    assert err(env.call("cw_configurations_list", entity=VALUES, parent_id=2, grandparent_id=1))["code"] == "invalid_argument"
    assert env.seen == []


def test_values_list_is_gone_when_only_reads_are_served():
    e = Env(("read",))
    assert "cw_configurations_list_restricted" not in e.names
    res = e.call("cw_configurations_list", entity=VALUES, parent_id=2, grandparent_id=1)
    assert err(res)["code"] == "invalid_argument" and e.seen == []


def test_no_write_row_exists():
    assert all(r["method"] == "GET" or r["entity"].endswith("/count") for r in ROWS)
    assert not [r for r in ROWS if r["kind"] not in READ_KINDS]


# ---- (b) `value` is never returned or queryable -------------------------------------------------------------------

VALUE_ARGS = {"parent_id": 2, "grandparent_id": 1}


@pytest.mark.parametrize("field", ["value", "VALUE", "Value"])
def test_value_refused_everywhere(env, field):
    env.handler = lambda r: ok([VALUE_REC])
    t = "cw_configurations_list_restricted"
    for args in ({"conditions": f'{field} = "x"'}, {"conditions": f'id > 1 and (inactiveFlag = false or {field} like "a%")'},
                 {"orderBy": f"{field} desc"}, {"orderBy": f"id,{field}"}, {"fields": f"id,{field}"},
                 {"query": {"childConditions": f"{field} = 1"}}):
        assert err(env.call(t, entity=VALUES, **VALUE_ARGS, **args))["code"] == "invalid_argument", args
    # count must not be a probe for the hidden text
    assert err(env.call("cw_configurations_count", entity=VALUES, **VALUE_ARGS, conditions=f'{field} = "hunter2"'))["code"] == "invalid_argument"
    assert err(env.call("cw_configurations_count", entity=VALUES, **VALUE_ARGS, conditions=f'{field} like "h%"'))["code"] == "invalid_argument"
    assert env.seen == []


def test_value_refused_on_the_other_entities(env):
    env.handler = lambda r: ok([])
    for args in ({"entity": "types/questions/info", "parent_id": 2}, {"entity": "types/info"}):
        for kw in ({"conditions": 'value = "x"'}, {"orderBy": "value"}, {"fields": "value"}):
            assert err(env.call("cw_configurations_list", **args, **kw))["code"] == "invalid_argument"
    assert env.seen == []


def test_value_not_in_describe_of_any_tool(env):
    for name, kw in (("cw_configurations_list_restricted", {"entity": VALUES}),
                     ("cw_configurations_count", {"entity": VALUES}),
                     ("cw_configurations_get", {"entity": VALUES, "id": 3}),
                     ("cw_configurations_list", {"entity": "types/questions/info"})):
        text = env.raw(name, describe=True, **kw)
        assert '"value"' not in text, name
    assert env.seen == []


def test_value_never_returned_by_restricted_list(env):
    env.handler = lambda r: ok([VALUE_REC])
    text = env.raw("cw_configurations_list_restricted", entity=VALUES, **VALUE_ARGS)
    assert "hunter2" not in text and '"value"' not in text
    assert '"id":3' in text and "Admin login" in text and "defaultFlag" in text
    assert env.seen[0].url.path == PREFIX + "/configurations/types/1/questions/2/values/info"


def test_value_never_returned_by_plain_get_or_count_even_if_upstream_sends_it(env):
    env.handler = lambda r: ok({**VALUE_REC, "fieldType": "Password"})
    text = env.raw("cw_configurations_get", entity=VALUES, id=3, **VALUE_ARGS)
    assert "hunter2" not in text and '"value"' not in text
    env.handler = lambda r: ok({"count": 2, "value": "hunter2"})
    text = env.raw("cw_configurations_count", entity=VALUES, **VALUE_ARGS)
    assert "hunter2" not in text and '"count":2' in text


def test_value_hidden_even_when_nested(env):
    env.handler = lambda r: ok([{"id": 1, "question": {"id": 2, "value": "hunter2"}, "items": [{"value": "hunter2"}]}])
    assert "hunter2" not in env.raw("cw_configurations_list_restricted", entity=VALUES, **VALUE_ARGS)


def test_question_metadata_stays_readable(env):
    env.handler = lambda r: ok([{"id": 2, "question": "Admin login", "fieldType": "Password", "entryType": "EntryField"}])
    text = env.raw("cw_configurations_list", entity="types/questions/info", parent_id=1)
    assert "Admin login" in text and '"fieldType":"Password"' in text
    env.handler = lambda r: ok([])
    res = env.call("cw_configurations_list", entity="types/questions/info", parent_id=1, conditions="fieldType = \"Password\" and inactiveFlag = false")
    assert "error" not in res


def test_values_count_still_works_with_allowed_conditions(env):
    env.handler = lambda r: ok({"count": 4})
    res = env.call("cw_configurations_count", entity=VALUES, conditions="inactiveFlag = false", **VALUE_ARGS)
    assert res == {"count": 4}
    assert env.seen[0].url.path == PREFIX + "/configurations/types/1/questions/2/values/info/count"
    assert dict(env.seen[0].url.params)["conditions"] == "inactiveFlag = false"


def test_values_info_by_id_row_is_question_metadata(env):
    env.handler = lambda r: ok({"id": 3, "question": "Admin login", "fieldType": "Text"})
    res = env.call("cw_configurations_get", entity=VALUES, id=3, **VALUE_ARGS)
    assert res["question"] == "Admin login"
    assert env.seen[0].url.path == PREFIX + "/configurations/types/1/questions/2/values/3/info"


@pytest.mark.parametrize("tool", ["create", "update", "replace", "delete", "action", "upload"])
def test_writes_do_not_exist(env, tool):
    with pytest.raises(Exception):
        env.call(f"cw_configurations_{tool}", entity="types/info")
    assert env.seen == []
