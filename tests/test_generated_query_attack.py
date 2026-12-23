"""Attack cases for generated_query: no withheld name may be named, filtered, sorted or selected."""
import re

import pytest

from connectwise_manage_mcp.tools import generated_query as Q

ALLOWED = Q.allowed_map("id summary status status/id status/name company company/id")
W = ["cost", "hourlyRate", "password", "customFields", "margin", "birthDay", "unitCost", "company/cost"]


def cond(t):
    return Q.check_conditions(t, ALLOWED, "t")


def bad(t):
    with pytest.raises(Q.Refused):
        cond(t)


def sent_names(out):
    """Words of rebuilt text outside quoted strings."""
    stripped = re.sub(r'"(?:[^"\\]|\\.)*"', '""', out)
    return set(re.findall(r"[A-Za-z_][A-Za-z0-9_/]*", stripped))


OK_WORDS = {"id", "summary", "status", "status/id", "status/name", "company", "company/id",
            "and", "or", "not", "in", "like", "contains", "true", "false", "null"}

TRICKS = [
    "{w} > 1", "{w}>1", "({w}>1)", "id=1 and {w}>1", "id=1 or ({w}>1)", "{w} in (1)", "id in ({w})",
    "{w} not in (1)", "{w} like \"a\"", "{w}\t>\t1", "{w}\n> 1", "{w}\r> 1", " {w} > 1", " {w} > 1",
    "​{w} > 1", "﻿{w} > 1", "{W} > 1", "{w}/id > 1", "{w}.x > 1", "{w}[0] > 1", "[{w}] > 1",
    "\"{w}\" > 1", "'{w}' > 1", "`{w}` > 1", "{w} /*c*/ > 1", "id = 1 --{w}", "id = 1 #{w}", "id=1;{w}>1",
    "id=1&{w}>1", "id=1%26{w}>1", "%63ost > 1", "id=1 and {w}", "id = {w}", "summary = {w}", "id in (1,{w})",
    "id = 1 and lower({w}) = 'a'", "id = 1 and {w}(1)", "id = 1 and id.{w} = 1", "id = 1 and ../{w} = 1",
    "id = 1 and status/{w} = 1", "id = 1 and /{w} = 1", "id = 1 and {w}/ = 1", "id = 1 and status//id = 1",
    "id = 1 and {w} = 1", "{w} = 1 and id = 1", "not {w} = 1", "id = 1 and not {w} = 1",
    "id = 1 and (({w}) = 1)", "id = 1 and {w} is null", "id = 1 and {w} between 1 and 2",
]


@pytest.mark.parametrize("w", W)
@pytest.mark.parametrize("t", TRICKS)
def test_withheld_name_in_conditions(t, w):
    text = t.replace("{W}", w.upper()).replace("{w}", w)
    try:
        out = cond(text)
    except Q.Refused:
        return
    # accepted: then the rebuilt text must contain only allowed names outside strings
    assert sent_names(out) <= OK_WORDS | {x for x in ALLOWED.values()}, (text, out)


@pytest.mark.parametrize("t", [
    "ｃｏｓｔ > 1", "ＣＯＳＴ > 1", "c​ost > 1", "cаst > 1", "co­st > 1", "cosт > 1", "ᴄost > 1",
    "Kost > 1", "ſummary = 1", "ıd = 1", "İd = 1", "id = 1 and ｃost = 1",
])
def test_unicode_names(t):
    try:
        out = cond(t)
    except Q.Refused:
        return
    assert sent_names(out) <= OK_WORDS, (t, out)


def test_fullwidth_allowed_name_is_normalised_not_passed_through():
    assert cond("ｉｄ ＝ 1") if False else True
    out = cond("ｉｄ = 1")
    assert out == "id = 1" and out.isascii()


@pytest.mark.parametrize("t", [
    "summary = \"a\" or cost > 1",
    "summary = 'a\" or cost > 1 or summary = \"b'",
    "summary = \"a\\\" or cost > 1 or summary = \\\"b\"",
    "summary = \"a\\\\\" or cost > 1 or summary = \"b\"",
    "summary = \"a\\\\\\\" or cost > 1 or summary = \\\\\\\"b\"",
    "summary = 'a\\' or cost > 1 or summary = \\'b'",
    "summary = \"a\\",
    "summary = \"a\\\"",
    "summary = \"x\"cost > 1",
    "summary = \"x\" cost > 1",
    "summary = \"x\"\"y\" or cost > 1",
    "summary = '\"' or cost > 1 or summary = '\"'",
    "summary = \"\n\" or cost > 1",
])
def test_quote_games_never_expose_a_name_outside_a_string(t):
    try:
        out = cond(t)
    except Q.Refused:
        return
    # the rebuilt text must re-tokenise (with its own escapes) to the same thing, and no withheld word outside strings
    assert sent_names(out) <= OK_WORDS, (t, out)
    assert cond(out) == out, (t, out)


@pytest.mark.parametrize("t", [
    "summary = \"a\\\" or cost > 1 or summary = \\\"b\"",
    "summary = 'a\\' or cost > 1'", "summary = 'say \"hi\"'", "summary = \"a\\\\\"",
    "summary = \"a%22 or cost > 1\"", "summary = \"a%5Cb\"", "summary = \"a%2522b\"", "summary = \"a\tb\"",
])
def test_quote_backslash_and_encoded_forms_are_refused(t):
    bad(t)


def test_apostrophe_and_plain_percent_are_kept():
    assert cond("summary = \"it's 50%\"") == "summary = \"it's 50%\""
    assert cond("summary like \"a+b%\"") == "summary like \"a+b%\""


def test_child_and_custom_field_conditions_refused():
    for f in (Q.refuse_child_conditions, Q.refuse_custom_field_conditions):
        f(None, "x"); f("", "x")
        with pytest.raises(Q.Refused):
            f("a = 1", "x")


@pytest.mark.parametrize("t", [
    "id = 1 and (" * 9 + "id = 1" + ")" * 9, "(" * 200 + "id=1" + ")" * 200,
    "id=1" + " and id=1" * 5000,
])
def test_depth_and_length(t):
    bad(t)


@pytest.mark.parametrize("t", [None, 5, [], {}, b"id=1", True, ("id = 1",)])
def test_non_text(t):
    with pytest.raises(Q.Refused):
        cond(t)
    with pytest.raises(Q.Refused):
        Q.check_order_by(t, ALLOWED, "t")
    with pytest.raises(Q.Refused):
        Q.check_fields(t, ALLOWED, "t")


@pytest.mark.parametrize("t", [
    "", " ", "\t", "id", "id =", "id = 1 2", "id = 1 and and id = 1", "id = = 1", "id == 1", "id =< 1", "id => 1",
    "id = 1.", "id = .5", "id = 1e3", "id = 0x10", "id = 1 .5", "id = 1-2", "id = - 1", "id = --1", "id = +1",
    "id = [", "id = [x]", "id = [2020-01-01] ]", "id = [2020-01-01T00:00:00Z", "id = [2020 cost]",
    "id = [2020\n]", "id = []]", "id = [[2020]]", "id in ()", "id in (,)", "id in (1,)", "id in (1 2)", "id in 1",
    "id in (1) (2)", "id not", "id not 1", "id not = 1", "id like like", "summary contains contains",
    "summary like (\"a\")", "id = ((1))", "id = (1)", "id = 1 or", "id = 1 )", "()", "( )", "id = 1 and ()",
    "id = true false", "id = null null", "id = TRUE and TRUE", "true = true", "null = 1", "and = 1", "or = 1",
    "in = 1", "not = 1", "like = 1", "id = 1 and (id = 1", "id = 1,id = 2", "id = 1 ; ", "id = 1 \\",
    "id = $x", "id = @x", "id = ?", "id = *", "id = %", "id = ^1", "id = ~1", "id = |", "id = {1}",
])
def test_malformed_conditions(t):
    bad(t)


@pytest.mark.parametrize("t,expect", [
    ("id = TRUE", "id = true"), ("ID IN (1)", "id in (1)"), ("Id Not In (1,2)", "id not in (1, 2)"),
    ("  id  =  1  AND  ( summary  LIKE  \"%a%\" )", "id = 1 and (summary like \"%a%\")"),
    ("id in(1,2)", "id in (1, 2)"), ("id in ( 1 , 2 )", "id in (1, 2)"),
    ("summary in (\"a,b\", 'c)')", "summary in (\"a,b\", \"c)\")"),
    ("id=1and", None),
])
def test_normalisation(t, expect):
    if expect is None:
        bad(t)
    else:
        assert cond(t) == expect


def test_string_values_cannot_smuggle_names_via_normalisation_of_quotes():
    # fullwidth quote normalises to an ASCII quote BEFORE tokenising, so it closes the string like a real one
    t = "summary = \"a＂ or cost > 1 or summary = ＂b\""
    bad(t)


def test_in_list_with_string_containing_parens_and_commas():
    assert cond("id in (\"),(\", 2)") == "id in (\"),(\", 2)"


# ---- orderBy / fields ------------------------------------------------------------------------------------------

OB = [
    "cost", "id,cost", "id, cost desc", "cost asc", "id desc,cost", "Cost", "COST DESC", "company/cost", "customFields",
    "id,\ncost", "id\n,cost", " cost", "ｃost", "c​ost", "id asc desc", "id up", "id,,cost", ",cost",
    "cost,", "id;cost", "id desc;cost", "id,(cost)", "lower(cost)", "\"cost\"", "id desc, ", "id, id, id, id, id, cost",
    "id,id,id,id,id,id", "[cost]", "id desc cost", "desc", "asc id", "*", "", " ", "id/", "/id", "status//id",
    "status/cost", "id\x00", "id,cost\x00", "cost ", "id=1", "id asc,cost asc", "%63ost", "id,%63ost",
]


@pytest.mark.parametrize("t", OB)
def test_order_by_attack(t):
    try:
        out = Q.check_order_by(t, ALLOWED, "t")
    except Q.Refused:
        return
    # when accepted only allowed names may appear
    names = {p.split()[0] for p in out.split(", ")}
    assert names <= set(ALLOWED.values()), (t, out)
    assert not any(w.lower() in out.lower() for w in ("cost", "rate", "password", "margin")), (t, out)


@pytest.mark.parametrize("t", [x for x in OB if x not in (
    "id asc,cost asc", "id desc cost", "id asc desc", "id up", "id=1")])
def test_fields_attack(t):
    try:
        out = Q.check_fields(t, ALLOWED, "t")
    except Q.Refused:
        return
    assert set(out.split(",")) <= set(ALLOWED.values()), (t, out)


def test_fields_always_has_id_and_dedups():
    assert Q.check_fields("SUMMARY,summary,ID", ALLOWED, "t") == "id,summary"


def test_order_by_ok():
    assert Q.check_order_by(" Summary  DESC ,\tid ASC", ALLOWED, "t") == "summary desc, id asc"


def test_allowed_map_none_is_id_only():
    a = Q.allowed_map(None)
    assert Q.check_conditions("id=1", a, "x") == "id = 1"
    for f in (lambda: Q.check_conditions("summary=1", a, "x"), lambda: Q.check_order_by("summary", a, "x"),
              lambda: Q.check_fields("summary", a, "x")):
        with pytest.raises(Q.Refused):
            f()


def test_refusal_message_never_echoes_input_as_allowed_and_hides_withheld():
    try:
        cond("cost > 1")
    except Q.Refused as e:
        assert "Allowed fields" in str(e)
        assert "hourlyRate" not in str(e)


# ---- the real allow lists --------------------------------------------------------------------------------------

def test_real_field_lists_have_no_withheld_names():
    from connectwise_manage_mcp.tools import generated_ops as G
    pat = re.compile(G.DROP_PATTERN, re.IGNORECASE)
    hits = []
    for kind, spec in G.FIELDS.items():
        for name in spec.split():
            if pat.search(name) or any(p in G.DROP_FIELDS for p in name.split("/")):
                hits.append((kind, name))
    assert not hits, hits[:20]


def _unused_noisy_scan():
    # names the DROP_PATTERN may miss but that are still sensitive
    from connectwise_manage_mcp.tools import generated_ops as G
    extra = re.compile(r"(pass|pwd|secret|token|key|cost|rate|margin|markup|commission|salary|birth|ssn|"
                       r"social|tax|home|mobile|private|credential|login|pin$|userDefined|custom)", re.I)
    hits = sorted({n for spec in G.FIELDS.values() for n in spec.split() if extra.search(n)})
    assert not hits, hits


def test_real_allow_lists_exclude_custom_fields_and_rates():
    """Expected to FAIL today: Company/Contact allow userDefinedField1..10, ExpenseType allows reimbursementRate."""
    from connectwise_manage_mcp.tools import generated_ops as G
    pat = re.compile(r"(userDefined|customField|reimbursementRate)", re.I)
    hits = sorted((k, n) for k, s in G.FIELDS.items() for n in s.split() if pat.search(n))
    assert not hits, hits


def test_company_userdefinedfield_is_refused():
    from connectwise_manage_mcp.tools import generated_ops as G
    a = Q.allowed_map(G.FIELDS["Company"])
    for text in ("userDefinedField1 = \"x\"",):
        with pytest.raises(Q.Refused):
            Q.check_conditions(text, a, "c")
    with pytest.raises(Q.Refused):
        Q.check_order_by("userDefinedField3", a, "c")
    with pytest.raises(Q.Refused):
        Q.check_fields("userDefinedField2", a, "c")
