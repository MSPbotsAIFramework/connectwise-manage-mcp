"""Merged tools for the spec-generated ConnectWise Manage operations.

One tool per (module, kind): `cw_<module>_<kind>`, plus `_restricted` for reads of sensitive records and `_high_risk` for
risky actions. The record kind is the argument `entity`; the row of generated_ops is chosen by (module, kind, entity) and the
set of ids given. Every tool is shipped switched off (explicit.py). Only the classes in `served` are registered; the rest is
built the same way and stays callable through `build_tools` for tests until the lead widens SERVED.

Reads: `conditions`, `orderBy` and `fields` are rebuilt from a whitelist (generated_query.py) and the answer is trimmed by
generated.slim, so a withheld field can be neither asked for nor read. Changes are sent once (generated_client.py) and an
unclear outcome says so.
"""
import base64
import binascii
import inspect
import json
import logging
import re
import time
from typing import Annotated, Any
from urllib.parse import quote, urlencode

from mcp.types import ToolAnnotations
from pydantic import Field

from .. import _json, credentials
from ..config import Settings
from . import explicit
from . import generated as G
from . import generated_ops as _gops
from . import generated_query as Q
from .generated_client import GeneratedClient, GenError

log = logging.getLogger("connectwise_manage_mcp")

SERVED = G.SERVED
UNTESTED = G.UNTESTED
MARK = "[not yet tested with a live account]"

DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 50
MAX_CHARS = 24000
UPLOAD_MAX_BYTES = 3 * 1024 * 1024
DOWNLOAD_MAX_BYTES = 100_000
MAX_LISTED = 6000  # characters of entity names kept in a tool description or an error text

IDS = ("id", "parent_id", "grandparent_id")
_ID_WIRE = {"id": "id", "parentId": "parent_id", "grandparentId": "grandparent_id", "grandParentId": "grandparent_id"}
_ENTITY = re.compile(r"[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)*")
_BAD_SEG = re.compile(r"[/\\?#%\x00-\x1f\x7f]")
_STRING_ARG = re.compile(r"[\x00-\x1f\x7f]")

READ_KINDS = ("list", "get", "count", "search", "download")
WRITE_KINDS = ("create", "update", "replace", "action", "upload", "delete", "secret")
# The one kind whose answer carries a secret in plain text; its rows are the only ones not trimmed by generated.slim.
SECRET_KIND = "secret"

HELP = {
    "list": "List records of a {m} entity. Nested entities need parent_id (and grandparent_id). Optional: conditions "
            '(field op value; strings in double quotes, dates as [2026-01-31T00:00:00Z], and/or), orderBy ("id desc"), '
            "fields (comma separated), page, pageSize (max {mx}), pageId. Only fields of the record may be named; "
            "withheld ones are refused. The answer says how to get the next page.",
    "get": "Get one {m} record by id (parent_id and grandparent_id for nested entities). Optional: fields.",
    "count": "Count {m} records, optionally with conditions (same syntax and field rules as list).",
    "search": "Search {m} records with a JSON body {{conditions, orderBy}} (same syntax and field rules as list).",
    "download": "Download a {m} file as base64 (cut at {dl} bytes; the answer says so). Needs id.",
    "create": "Create a {m} record (POST). body is the record as a JSON object. Sent once.",
    "update": "Change a {m} record (PATCH). Needs id; body is a JSON Patch list [{{op: add|replace|remove, path, value}}]. Sent once.",
    "replace": "Replace a {m} record (PUT). Needs id; body is the whole record: PUT replaces the whole record, fields left out are cleared. Sent once.",
    "action": "Run a {m} action (POST to a sub-path such as merge or bulk). body as the entity needs. Sent once.",
    "upload": "Upload a {m} file. body: {{file: {{filename, content_base64, content_type}}, plus the other form fields}}. "
              "Sent once; max {ul} bytes.",
    "secret": "Returns a password / secret in plain text: creates a NEW {m} API public/private key pair (POST, a change) and "
              "returns it once; the private key cannot be recovered after this response, so store it now. "
              "Needs path_args.memberIdentifier. Sent once.",
    "delete": "Delete a {m} record (DELETE). Needs id. Cannot be undone unless ConnectWise says otherwise. Sent once.",
}
SUFFIX_NOTE = {
    "restricted": " Sensitive records: restricted use.",
    "high_risk": " High risk: merges, exports, deactivations and similar; check with the user first.",
}
# Side effects of writes, by (method, path) of the spec: shown by describe and summed up in the tool description.
_CONVERT = "Irreversible: converts the record into another kind; check with the user first."
_NOTIFY = "May notify people (notifyResource, automaticEmail* and processNotifications flags in the body): set them off unless emails are wanted."
_SCHED_DEL = "May send a cancellation mail to the assigned member (notifyResource); the entry is removed."
SIDE_EFFECTS = {
    ("POST", "/service/tickets/{parentId}/convert"): _CONVERT,
    ("POST", "/project/tickets/{parentId}/convert"): _CONVERT,
    ("POST", "/sales/opportunities/{id}/convertToAgreement"): _CONVERT,
    ("POST", "/sales/opportunities/{id}/convertToProject"): _CONVERT,
    ("POST", "/sales/opportunities/{id}/convertToSalesOrder"): _CONVERT,
    ("POST", "/sales/opportunities/{id}/convertToServiceTicket"): _CONVERT,
    ("POST", "/sales/orders/{id}/convertToAgreement"): _CONVERT,
    ("POST", "/sales/orders/{id}/convertToProject"): _CONVERT,
    ("POST", "/sales/orders/{id}/convertToServiceTicket"): _CONVERT,
    ("POST", "/service/tickets/{parentId}/merge"): "Irreversible: merges tickets into one; the merged ones cannot be restored.",
    ("POST", "/company/companies/{id}/merge"): "Irreversible: merges companies into one.",
    ("POST", "/service/tickets/{parentId}/attachChildren"): "Changes the parent of the child tickets; may notify the resources.",
    ("PUT", "/service/tickets/{id}"): _NOTIFY,
    ("PATCH", "/project/tickets/{id}"): _NOTIFY,
    ("PUT", "/project/tickets/{id}"): _NOTIFY,
    ("POST", "/project/tickets"): _NOTIFY,
    ("PUT", "/service/tickets/{parentId}/notes/{id}"): _NOTIFY,
    ("PATCH", "/service/tickets/{parentId}/notes/{id}"): _NOTIFY,
    ("PUT", "/project/tickets/{parentId}/notes/{id}"): _NOTIFY,
    ("PATCH", "/project/tickets/{parentId}/notes/{id}"): _NOTIFY,
    ("POST", "/project/projects/{parentId}/notes"): _NOTIFY,
    ("PUT", "/project/projects/{parentId}/notes/{id}"): _NOTIFY,
    ("PATCH", "/project/projects/{parentId}/notes/{id}"): _NOTIFY,
    ("POST", "/service/tickets/{id}/copy"): "Creates a new ticket; may notify the resources.",
    ("PUT", "/schedule/entries/{id}"): "May notify the assigned member (notifyResource in the body).",
    ("DELETE", "/schedule/entries/{id}"): _SCHED_DEL,
    ("DELETE", "/schedule/entries/{id}/{notifyResource}"): _SCHED_DEL + " notifyResource=true sends the cancellation mail.",
    ("POST", "/system/members/{memberIdentifier}/tokens"): "Creates a new API key pair for the member; the private key is shown only in this answer and cannot be recovered.",
    ("POST", "/system/members/{id}/deactivate"): "Deactivates the member; check with the user first.",
}
KIND_SIDE_EFFECT = {"replace": "PUT replaces the whole record: fields left out of body are cleared or reset."}


def _side_effect(row: dict) -> str:
    return SIDE_EFFECTS.get((row["method"], row["path"])) or KIND_SIDE_EFFECT.get(row["kind"], "")


COMMON_NOTE = (
    " Call with describe=true (and no id or body) to see the parameters and fields of an entity; "
    "path_args fills non-numeric path parts, query other documented query parameters."
)


class Refuse(Exception):
    """The arguments are not acceptable; nothing was sent."""


def _err(code: str, message: str, retryable: bool = False) -> str:
    return _json.error(code, message[:1200], retryable)


# ---- answers -------------------------------------------------------------------------------------------------------


_LABEL_KEYS = frozenset(("name", "description", "id", "identifier", "type", "key", "caption", "setting", "title", "field", "label"))
_VALUE_KEYS = frozenset(("value", "values", "optionvalue", "display", "oldvalue", "newvalue", "old_value", "new_value"))


def _hides_value(o: dict) -> bool:
    """A name/value record whose label (name, description, id, type, key, ...) names something withheld."""
    for k, v in o.items():
        if str(k).lower() in _LABEL_KEYS and isinstance(v, str) and _gops.withheld(re.sub(r"[\s-]+", "_", v.strip())):
            return True
    return False


def _tidy(o: Any, module: str = "") -> Any:
    """Drop link noise, rate-like keys, withheld keys (global and of `module`) and everything of `_info` except lastUpdated.

    Also: `value` of a record whose description or id is withheld, and the query string of a marketing url."""
    if isinstance(o, dict):
        out = {}
        hide_value = any(str(k).lower() in _VALUE_KEYS for k in o) and _hides_value(o)
        for k, v in o.items():
            key = str(k)
            if key.lower().endswith("_href") or _gops.withheld_read(key, module) or (hide_value and key.lower() in _VALUE_KEYS):
                continue
            if module.lower() == "marketing" and key.lower() == "url" and isinstance(v, str):
                v = re.split(r"[?#]", v, 1)[0]
            if key == "_info":
                v = {a: b for a, b in v.items() if a == "lastUpdated"} if isinstance(v, dict) else None
            else:
                v = _tidy(v, module)
            out[k] = v
        return out
    if isinstance(o, list):
        return [_tidy(v, module) for v in o]
    return o


def _module_of(row: dict) -> str:
    """Module whose withheld names apply to the answers of `row` (configuration records also follow `configurations`)."""
    mod = row["module"]
    return mod + "+configurations" if row["entity"].lower().startswith("configurations") and mod != "Configurations" else mod


def _clean(o: Any, module: str = "") -> Any:
    return G.slim(_tidy(o, module))


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _record_text(data: Any, module: str = "") -> str:
    text = _dump(_clean(data, module))
    if len(text) > MAX_CHARS:
        text = _dump({
            "truncated": True,
            "note": f"The answer is {len(text)} characters; the first {MAX_CHARS - 600} are shown. Ask for fewer fields with fields.",
            "partial": text[: MAX_CHARS - 600],
        })
    return text


def _divisor_up_to(n: int, k: int) -> int:
    for d in range(min(k, n), 0, -1):
        if n % d == 0:
            return d
    return 1


def _list_text(rows: list, link_next: bool | None, page: int | None, size: int | None, cursor: bool, paged: bool,
               module: str = "") -> str:
    items = [_clean(r, module) for r in rows]
    full = bool(size) and len(rows) >= size
    more = link_next if link_next is not None else (full and paged)
    out: dict[str, Any] = {"items": items, "count": len(items)}
    if paged:
        out["page_id" if cursor else "page"] = page
        out["page_size"] = size
    shown, truncated = len(items), False
    if len(_dump({**out, "has_more": True, "next": "x" * 300})) > MAX_CHARS:
        budget = MAX_CHARS - len(_dump({**out, "items": []})) - 500
        k, used = 0, 0
        for it in items:
            used += len(_dump(it)) + 1
            if used > budget:
                break
            k += 1
        k = max(k, 1)
        shown = _divisor_up_to(size, k) if size and paged and not cursor else k
        shown = min(shown, k) if not (size and paged and not cursor) else shown
        truncated = shown < len(items)
        out["items"], out["count"] = items[:shown], shown
    if truncated:
        out["truncated"] = True
        more = True
    out["has_more"] = bool(more)
    if more:
        if cursor:
            last = rows[shown - 1].get("id") if rows and isinstance(rows[shown - 1], dict) else None
            out["next"] = (
                f"Call again with pageId={last} and pageSize={size}, same entity and filters." if last is not None
                else "Call again with a narrower conditions filter."
            )
        elif paged:
            if truncated:
                nsize = shown
                npage = ((page - 1) * size + shown) // nsize + 1
                out["note"] = f"Cut to {shown} rows to fit the size limit."
            else:
                nsize, npage = size, page + 1
            out["next"] = f"Call again with page={npage} and pageSize={nsize}, same entity and filters."
        else:
            out["next"] = "More rows exist; narrow the result with conditions."
    return _dump(out)


# ---- argument checks -----------------------------------------------------------------------------------------------


def _whole(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise Refuse(f"{name} must be a whole number of 1 or more.")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value)
    if not isinstance(value, int) or not 1 <= value < 2**63:
        raise Refuse(f"{name} must be a whole number of 1 or more.")
    return value


def _segment(value: Any, name: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise Refuse(f"path_args.{name} must be text or a number.")
    s = str(value)
    if s in ("", ".", "..") or _BAD_SEG.search(s) or len(s) > 200:
        raise Refuse(f"path_args.{name} is not a valid path value.")
    return quote(s, safe="")


def _entity_key(entity: Any) -> str | None:
    if not isinstance(entity, str):
        return None
    e = entity.strip().strip("/")
    return e.lower() if _ENTITY.fullmatch(e) else ""


def _body_shape(row: dict) -> str:
    b = row["body"]
    desc = b.get("desc") or ""
    if row["kind"] == "update" or "JSON Patch" in desc:
        return "patch"
    if desc.startswith("JSON array"):
        return "array"
    if desc.startswith("JSON object"):
        return "object"
    return "any"


# Names of withheld records that no request body may carry, whatever the module.
_BODY_REFUSED = frozenset(n.lower() for n in (
    "myAccount", "membertemplates", "memberTemplates", "emailSetups", "ssoConfigurations", "reportingServices",
    "userDefinedFields", "customFields",
))


# Money and rate values a body of these modules may carry (to create or update a record); answers never echo them.
_BODY_MONEY = {
    "expense": frozenset(n.lower() for n in _gops.DROP_BY_MODULE["expense"]) - {"fileurl", "oldvalue", "newvalue", "value", "message"},
    "time": frozenset(n.lower() for n in _gops.DROP_BY_MODULE["time"]),
}
_BODY_RATES = frozenset(("hourlyrate",))


def _body_withheld(key: str, module: str) -> bool:
    low = key.lower()
    if low in _BODY_REFUSED:
        return True
    if module.lower() in _BODY_MONEY and (low in _BODY_MONEY[module.lower()] or low in _BODY_RATES):
        return False
    return _gops.withheld(key, module)


def _refuse_withheld(o: Any, module: str) -> None:
    """Refuse a body that names a withheld field anywhere (keys at any depth, and the paths of JSON Patch items)."""
    if isinstance(o, dict):
        for k, v in o.items():
            key = str(k)
            if _body_withheld(key, module):
                raise Refuse(f"The field {key[:60]!r} is withheld and cannot be written. Nothing was sent.")
            _refuse_withheld(v, module)
    elif isinstance(o, list):
        for v in o:
            _refuse_withheld(v, module)


def _refuse_withheld_body(body: Any, module: str, shape: str) -> None:
    if shape == "patch" and isinstance(body, list):
        for item in body:
            path = str(item.get("path", "")) if isinstance(item, dict) else ""
            parts = [p for p in path.split("/") if p]
            if any(_body_withheld(p, module) for p in parts):
                raise Refuse(f"The field {path[:60]!r} is withheld and cannot be written. Nothing was sent.")
            if isinstance(item, dict) and "value" in item:
                _refuse_withheld(item["value"], module)
        return
    _refuse_withheld(body, module)


def _check_body(row: dict, body: Any) -> Any:
    b = row["body"]
    if b is None:
        if body is not None:
            raise Refuse("This operation takes no body.")
        return None
    if body is None:
        if b.get("req"):
            raise Refuse("body is required. Call with describe=true to see what it holds.")
        return None
    shape = _body_shape(row)
    if shape in ("patch", "array", "any") and isinstance(body, list):
        if not body or len(body) > 500:
            raise Refuse("body must be a non-empty list of at most 500 items.")
        if shape == "patch":
            for item in body:
                if not isinstance(item, dict) or set(item) - {"op", "path", "value"}:
                    raise Refuse("Each body item must be {op, path, value}.")
                if item.get("op") not in ("add", "replace", "remove"):
                    raise Refuse("op must be add, replace or remove.")
                if not isinstance(item.get("path"), str) or not item["path"].strip("/ "):
                    raise Refuse("Each patch item needs a path.")
                if item["op"] != "remove" and "value" not in item:
                    raise Refuse("add and replace need a value.")
        return body
    if shape in ("object", "any") and isinstance(body, dict):
        return body
    raise Refuse({"patch": "body must be a JSON Patch list [{op, path, value}].", "array": "body must be a JSON list.",
                  "object": "body must be a JSON object.", "any": "body must be a JSON object or list."}[shape])


OWN_BODY_SEARCH = frozenset((
    "/system/bundles/count", "/system/info/links/{id}/resolveurl", "/procurement/invoicegrouping/count", "/system/workflows/testDraft",
))


def _own_search_body(row: dict) -> bool:
    """Search-class rows whose body is not {conditions, orderBy} but the operation's own record."""
    return row["body"] is not None and row["path"] in OWN_BODY_SEARCH


def _check_search_body(row: dict, body: Any, allowed_for) -> dict:
    if _own_search_body(row):
        checked = _check_body(row, body)
        if checked is not None:
            _refuse_withheld_body(checked, row["module"], _body_shape(row))
        return checked or {}
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise Refuse("body must be an object {conditions, orderBy}.")
    extra = set(body) - {"conditions", "orderBy"}
    if extra:
        raise Refuse(f"body may only hold conditions and orderBy, not {', '.join(sorted(map(str, extra)))}.")
    allowed, label = allowed_for(row)
    out = {}
    try:
        if body.get("conditions") is not None:
            out["conditions"] = Q.check_conditions(body["conditions"], allowed, label)
        if body.get("orderBy") is not None:
            out["orderBy"] = Q.check_order_by(body["orderBy"], allowed, label)
    except Q.Refused as exc:
        raise Refuse(str(exc)) from exc
    return out


def _check_extra_query(row: dict, query: Any) -> dict[str, Any]:
    if query is None:
        return {}
    if not isinstance(query, dict):
        raise Refuse("query must be an object of parameter names and values.")
    declared = {p["wire"]: p for p in row["params"] if p["loc"] == "query" and p["wire"] not in STD_QUERY}
    out = {}
    for k, v in query.items():
        p = declared.get(k)
        if p is None:
            raise Refuse(f"query.{k} is not a parameter of this operation. Known: {', '.join(sorted(declared)) or 'none'}.")
        if p["type"] == "integer":
            out[k] = _whole(v, f"query.{k}")
        elif p["type"] == "boolean":
            if isinstance(v, bool):
                out[k] = "true" if v else "false"
            elif isinstance(v, str) and v.strip().lower() in ("true", "false"):
                out[k] = v.strip().lower()
            else:
                raise Refuse(f"query.{k} must be true or false.")
        elif isinstance(v, (str, int, float)) and not isinstance(v, bool) and not _STRING_ARG.search(str(v)) and len(str(v)) <= 200:
            if p.get("enum") and str(v) not in map(str, p["enum"]):
                raise Refuse(f"query.{k} must be one of: {', '.join(map(str, p['enum']))}.")
            out[k] = v
        else:
            raise Refuse(f"query.{k} is not a valid value.")
    return out


STD_QUERY = frozenset(("conditions", "childConditions", "customFieldConditions", "orderBy", "fields", "page", "pageSize", "pageId"))


def _check_upload(body: Any) -> tuple[dict, dict, str]:
    """(form data, files, summary) of an upload body {file: {filename, content_base64, content_type}, <fields>}."""
    if not isinstance(body, dict) or not isinstance(body.get("file"), dict):
        raise Refuse("body must be {file: {filename, content_base64, content_type}, <other form fields>}.")
    f = body["file"]
    name, raw = f.get("filename"), f.get("content_base64")
    if not isinstance(name, str) or not name.strip() or len(name) > 200 or re.search(r'[/\\"\x00-\x1f\x7f]', name) or ".." in name:
        raise Refuse("file.filename must be a plain file name.")
    if not isinstance(raw, str) or not raw:
        raise Refuse("file.content_base64 must be base64 text.")
    if len(raw) * 3 // 4 > UPLOAD_MAX_BYTES + 3:
        raise Refuse(f"The file is too large; the limit is {UPLOAD_MAX_BYTES} bytes.")
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise Refuse("file.content_base64 is not valid base64.") from exc
    if len(data) > UPLOAD_MAX_BYTES:
        raise Refuse(f"The file is too large; the limit is {UPLOAD_MAX_BYTES} bytes.")
    ctype = f.get("content_type") or "application/octet-stream"
    if not isinstance(ctype, str) or not re.fullmatch(r"[\w.+-]+/[\w.+-]+", ctype):
        raise Refuse("file.content_type is not a media type.")
    form = {}
    for k, v in body.items():
        if k == "file":
            continue
        if not isinstance(k, str) or not re.fullmatch(r"[A-Za-z0-9_]+", k) or isinstance(v, (dict, list)) or v is None:
            raise Refuse(f"Form field {k!r} must be text, a number or true/false.")
        form[k] = ("true" if v else "false") if isinstance(v, bool) else str(v)
    return form, {"file": (name, data, ctype)}, name


# ---- table ---------------------------------------------------------------------------------------------------------


def _variant(row: dict) -> str:
    if row["cls"] == "restricted_read":
        return "restricted"
    if row["cls"] == "high_risk" and row["kind"] != "delete":
        return "high_risk"
    return ""


def tool_name(row: dict) -> str:
    if row.get("tool"):
        return row["tool"]
    v = _variant(row)
    return f"cw_{row['module'].lower()}_{row['kind']}" + (f"_{v}" if v else "")


def _row_ids(row: dict) -> tuple[frozenset, dict[str, dict]]:
    ids, others = set(), {}
    for p in row["params"]:
        if p["loc"] != "path":
            continue
        if p["wire"] in _ID_WIRE:
            ids.add(_ID_WIRE[p["wire"]])
        else:
            others[p["wire"]] = p
    return frozenset(ids), others


def _wire_for(row: dict, arg: str) -> str:
    return next(p["wire"] for p in row["params"] if p["loc"] == "path" and _ID_WIRE.get(p["wire"]) == arg)


class Table:
    """Rows grouped into tools, with the lookup of a row by entity and ids."""

    def __init__(self, ops: list[dict], fields: dict[str, str], served: tuple[str, ...]):
        self.fields = fields
        self.tools: dict[str, list[dict]] = {}
        self.index: dict[str, dict[str, list[dict]]] = {}
        self.schema: dict[tuple[str, str], str] = {}
        for row in ops:
            if row["kind"] in ("list", "get") and row.get("rs"):
                self.schema.setdefault((row["module"], row["entity"].lower()), row["rs"])
        for row in ops:
            if row["cls"] not in served or row["kind"] not in READ_KINDS + WRITE_KINDS:
                continue
            name = tool_name(row)
            self.tools.setdefault(name, []).append(row)
            self.index.setdefault(name, {}).setdefault(row["entity"].lower(), []).append(row)

    def entities(self, name: str) -> list[str]:
        kind = self.tools[name][0]["kind"]
        seen = {}
        for r in self.tools[name]:
            e = r["entity"]
            if kind == "count" and e.endswith("/count"):
                e = e[: -len("/count")]
            elif kind == "search" and e.endswith("/search"):
                e = e[: -len("/search")]
            seen[e] = None
        return sorted(seen, key=str.lower)

    def candidates(self, name: str, entity: str) -> list[dict]:
        idx = self.index[name]
        kind = self.tools[name][0]["kind"]
        if entity in idx:
            return idx[entity]
        if kind in ("count", "search") and f"{entity}/{kind}" in idx:
            return idx[f"{entity}/{kind}"]
        if kind == "download":
            near = [k for k in idx if k.startswith(entity + "/") and k.count("/") == entity.count("/") + 1]
            if len(near) == 1:
                return idx[near[0]]
        return []

    def allowed_for(self, row: dict) -> tuple[dict[str, str], str]:
        rs = row.get("rs")
        if not rs or rs == "Count":
            base = re.sub(r"/(count|search)$", "", row["entity"]).lower()
            rs = self.schema.get((row["module"], base))
        return Q.allowed_map(self.fields.get(rs) if rs else None), row["entity"]

    def bulk_allowed(self, row: dict) -> tuple[dict[str, str], str]:
        """Allowed filter names of a bulk DELETE: those of the list row of the same record kind, else only `id`."""
        rs = self.schema.get((row["module"], re.sub(r"/bulk$", "", row["entity"].lower())))
        return Q.allowed_map(self.fields.get(rs) if rs else None), row["entity"]


def _listed(names: list[str]) -> str:
    text = ", ".join(names)
    if len(text) > MAX_LISTED:
        text = text[:MAX_LISTED].rsplit(", ", 1)[0] + ", ... (more; ask with describe=true)"
    return text


def _needs(rows: list[dict]) -> str:
    opts = []
    for r in rows:
        ids, others = _row_ids(r)
        need = [a for a in IDS if a in ids] + [f"path_args.{k}" for k in others]
        opts.append(" and ".join(need) or "no ids")
    return "; or ".join(sorted(set(opts)))


def select_row(table: Table, name: str, entity: Any, args: dict) -> dict:
    key = _entity_key(entity)
    if key is None or key == "":
        known = _listed(table.entities(name))
        raise Refuse(f"Unknown entity {str(entity)[:60]!r}. Known entities for {name}: {known}.")
    cands = table.candidates(name, key)
    if not cands:
        raise Refuse(f"Unknown entity {key!r} for {name}. Known entities: {_listed(table.entities(name))}.")
    given = {a for a in IDS if args.get(a) is not None}
    path_args = args.get("path_args")
    if path_args is not None and not isinstance(path_args, dict):
        raise Refuse("path_args must be an object such as {\"memberIdentifier\": \"jsmith\"}.")
    keys = set(path_args or {})
    for a in given:
        _whole(args[a], a)
    if "parent_id" in given and "id" not in given:
        # rows whose only id sits mid-path ({id} as the parent: campaigns/activities, groups/usages, ...)
        mid = [r for r in cands if _row_ids(r)[0] == {"id"} and not r["path"].rstrip("/").endswith("{id}")]
        if mid and not [r for r in cands if _row_ids(r)[0] == given]:
            args["id"], args["parent_id"] = args["parent_id"], None
            given = {"id"} | (given - {"parent_id"})
    fits = [r for r in cands if _row_ids(r)[0] == given and keys <= set(_row_ids(r)[1])]
    exact = [r for r in fits if set(_row_ids(r)[1]) == keys]
    if exact or fits:
        pick = (exact or fits)[0]
        if set(_row_ids(pick)[1]) - keys:
            raise Refuse(f"{key} needs {_needs([pick])}.")
        return pick
    raise Refuse(f"{key} does not take these ids. It needs {_needs(cands)}.")


def fill_path(row: dict, args: dict) -> str:
    path = re.sub(r"([^/{])\{", r"\1/{", row["path"])  # spec typo such as agreements/types{id}/copy
    for p in row["params"]:
        if p["loc"] != "path":
            continue
        if p["wire"] in _ID_WIRE:
            value = str(_whole(args[_ID_WIRE[p["wire"]]], _ID_WIRE[p["wire"]]))
        else:
            raw = (args.get("path_args") or {})[p["wire"]]
            value = str(_whole(raw, f"path_args.{p['wire']}")) if p["type"] == "integer" else _segment(raw, p["wire"])
        path = path.replace("{" + p["wire"] + "}", value)
    if row.get("kind") in ("list", "create") and row.get("sp", "").endswith("/") and not path.endswith("/"):
        path += "/"  # the spec path has a trailing slash; send it exactly
    return path


# ---- describe ------------------------------------------------------------------------------------------------------


def _describe_row(table: Table, row: dict) -> dict:
    ids, others = _row_ids(row)
    out: dict[str, Any] = {
        "entity": row["entity"], "method": row["method"], "path": row["path"], "summary": row.get("summary") or "",
        "needs": [a for a in IDS if a in ids] + [f"path_args.{k}" for k in others],
    }
    extra = [
        {"name": p["wire"], "type": p["type"], **({"one_of": p["enum"]} if p.get("enum") else {})}
        for p in row["params"] if p["loc"] == "query" and p["wire"] not in STD_QUERY
    ]
    if extra:
        out["query"] = extra
    if row["kind"] in ("list", "get", "count", "search"):
        allowed, _ = table.allowed_for(row)
        out["fields"] = sorted(allowed.values())
    note = _side_effect(row)
    if note:
        out["side_effects"] = note
    if row["body"]:
        out["body"] = row["body"].get("desc") or ""
        out["body_required"] = bool(row["body"].get("req"))
        out["body_shape"] = _body_shape(row)
    return out


def describe(table: Table, name: str, entity: Any, args: dict) -> str:
    if entity is None or entity == "":
        return _dump({"entities": table.entities(name)})
    key = _entity_key(entity)
    cands = table.candidates(name, key) if key else []
    if not cands:
        raise Refuse(f"Unknown entity {str(entity)[:60]!r}. Known entities: {_listed(table.entities(name))}.")
    given = {a for a in IDS if args.get(a) is not None}
    if given:
        match = [r for r in cands if _row_ids(r)[0] == given]
        cands = match or cands
    rows = [_describe_row(table, r) for r in cands]
    return _dump(rows[0] if len(rows) == 1 else {"entity": key, "variants": rows})


# ---- running -------------------------------------------------------------------------------------------------------


def _intarg(value: Any, name: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool):
        raise Refuse(f"{name} must be a whole number of {minimum} or more.")
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if not isinstance(value, int) or value < minimum or value >= 2**63:
        raise Refuse(f"{name} must be a whole number of {minimum} or more.")
    return value


def _query_checked(table: Table, row: dict, args: dict, declared: set[str]) -> tuple[dict[str, Any], dict]:
    """The query parameters of a read, rebuilt from the whitelist. Returns (params, paging info)."""
    allowed, label = table.allowed_for(row)
    params: dict[str, Any] = {}

    def need(name: str):
        if name not in declared:
            raise Refuse(f"{name} is not supported for {row['entity']}.")

    try:
        if args.get("conditions") is not None:
            need("conditions")
            params["conditions"] = Q.check_conditions(args["conditions"], allowed, label)
        if args.get("orderBy") is not None:
            need("orderBy")
            params["orderBy"] = Q.check_order_by(args["orderBy"], allowed, label)
        if args.get("fields") is not None:
            need("fields")
            params["fields"] = Q.check_fields(args["fields"], allowed, label)
    except Q.Refused as exc:
        raise Refuse(str(exc)) from exc
    info: dict[str, Any] = {"paged": False}
    if row["kind"] == "list":
        info["paged"] = "pageSize" in declared
        if info["paged"]:
            size = DEFAULT_PAGE_SIZE if args.get("pageSize") is None else min(_intarg(args["pageSize"], "pageSize"), MAX_PAGE_SIZE)
            params["pageSize"] = size
            info["size"] = size
            if args.get("pageId") is not None and "pageId" in declared:
                params["pageId"] = info["page"] = _intarg(args["pageId"], "pageId")
                info["cursor"] = True
            else:
                params["page"] = info["page"] = 1 if args.get("page") is None else _intarg(args["page"], "page")
                info["cursor"] = False
        elif any(args.get(k) is not None for k in ("page", "pageSize", "pageId")):
            raise Refuse(f"{row['entity']} is not paged.")
    return params, info


async def _read(table: Table, row: dict, args: dict, creds, settings, transport) -> str:
    declared = {p["wire"] for p in row["params"] if p["loc"] == "query"}
    path = fill_path(row, args)
    extra = _check_extra_query(row, args.get("query"))
    kind = row["kind"]
    if kind == "download":
        async with GeneratedClient(creds, settings, transport) as c:
            data, size, ctype = await c.download(path, extra, DOWNLOAD_MAX_BYTES)
        out: dict[str, Any] = {"content_base64": base64.b64encode(data).decode("ascii"), "content_type": ctype,
                               "size_bytes": size if size is not None else "unknown"}
        if size is None:
            seen = max(c.bytes_seen, len(data))
            out["truncated"] = seen > len(data) or len(data) >= DOWNLOAD_MAX_BYTES
            out["note"] = (f"The size was not declared: at least {seen} bytes exist. Only the first {len(data)} bytes are returned "
                           f"(limit {DOWNLOAD_MAX_BYTES}). The tool cannot fetch the rest; open or export the file in "
                           "ConnectWise to get all of it.")
        elif size > len(data):
            out["truncated"] = True
            out["note"] = (f"Only the first {len(data)} of {size} bytes are returned (limit {DOWNLOAD_MAX_BYTES}). "
                           "The tool cannot fetch the rest; open or export the file in ConnectWise to get all of it.")
        return _dump(out)
    json_body = None
    if kind == "search":
        json_body = _check_search_body(row, args.get("body"), table.allowed_for)
        params, info = {}, {"paged": False}
    else:
        if args.get("body") is not None:
            raise Refuse("This tool takes no body.")
        params, info = _query_checked(table, row, args, declared)
    params.update(extra)
    async with GeneratedClient(creds, settings, transport) as c:
        response = await c.read(row["method"], path, params or None, json=json_body)
    if response.status_code == 204 or not response.content.strip():
        return _dump({"items": [], "count": 0, "has_more": False}) if kind in ("list", "search") else _dump({"empty": True})
    try:
        data = response.json()
    except ValueError as exc:
        raise GenError("upstream_error", "ConnectWise answered with something that is not JSON. Try again shortly.", True) from exc
    if isinstance(data, list) and kind in ("list", "search"):
        link = response.headers.get("link")
        link_next = None if link is None else ("next" in response.links)
        return _list_text(data, link_next, info.get("page"), info.get("size"), bool(info.get("cursor")), info["paged"],
                          _module_of(row))
    return _record_text(data, _module_of(row))


def _lower_first(text: str) -> str:
    return text[:1].lower() + text[1:]


_BULK_TAIL = ("changelogs", "bulk")
_DONE_ACTIONS = ("convert", "merge", "attachchildren")


def _is_bulk_delete(row: dict) -> bool:
    """A DELETE that names no record: it removes whatever the filter matches."""
    return (row["kind"] == "delete" and "id" not in _row_ids(row)[0] and row["body"] is None
            and row["entity"].lower().rstrip("/").rsplit("/", 1)[-1] in _BULK_TAIL)


def _bulk_conditions(table: "Table", row: dict, query: Any) -> tuple[Any, str]:
    """(query without conditions, checked conditions text) for a bulk DELETE; refuses when there is no filter."""
    q = dict(query) if isinstance(query, dict) else query
    text = q.pop("conditions", None) if isinstance(q, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise Refuse(f"{row['entity']} deletes every record the filter matches, so query.conditions is required "
                     '(for example {"conditions": "id < 100"}). Nothing was sent.')
    allowed, label = table.bulk_allowed(row)
    try:
        return q, Q.check_conditions(text, allowed, label)
    except Q.Refused as exc:
        raise Refuse(str(exc)) from exc


def _item_status(item: Any) -> tuple[bool, Any]:
    if not isinstance(item, dict):
        return True, None
    for k in ("status", "statusCode", "httpStatus"):
        v = item.get(k)
        if isinstance(v, str) and v.isdigit():
            v = int(v)
        if isinstance(v, int) and not isinstance(v, bool) and 100 <= v < 600:
            return v < 300, v
    return not (item.get("error") or item.get("errors")), None


def _multi_status(first: Any, module: str) -> str | None:
    """Per-item report of a bulk answer that carries item statuses (HTTP 207), or None when it does not."""
    items = first if isinstance(first, list) else next(
        (v for k, v in first.items() if isinstance(v, list) and k in ("results", "items", "responses")), None
    ) if isinstance(first, dict) else None
    if not items or not all(isinstance(i, dict) for i in items) or not any(_item_status(i)[1] is not None for i in items):
        return None
    rows, failed = [], 0
    for n, item in enumerate(items):
        ok, status = _item_status(item)
        failed += not ok
        entry: dict[str, Any] = {"index": n, "ok": ok, "status": status}
        detail = {k: v for k, v in item.items() if k not in ("status", "statusCode", "httpStatus")}
        if detail:
            entry["detail"] = _clean(detail, module)
        rows.append(entry)
    out: dict[str, Any] = {"succeeded": len(items) - failed, "failed": failed, "results": rows}
    if failed:
        out["partial"] = failed < len(items)
        out["note"] = ("Partial success: the items marked ok were carried out, the others were not. Do not send the whole "
                       "request again; resend only the failed items." if failed < len(items) else
                       "No item was carried out.")
    return _dump(out)


def _not_done(row: dict, first: Any) -> None:
    """HTTP 200 answers of convert, merge and attachChildren that say success=false."""
    if isinstance(first, dict) and first.get("success") is False and row["path"].lower().rstrip("/").rsplit("/", 1)[-1].startswith(
        _DONE_ACTIONS
    ):
        reason = next((str(first[k])[:300] for k in ("message", "error", "errors", "reason") if first.get(k)), "")
        raise GenError("upstream_error", "Not carried out: ConnectWise answered 200 but success is false."
                       + (f" Reason: {reason}" if reason else "") + " Nothing was changed; fix the cause and send it again.")


_SECRET_KEYS = ("publicKey", "privateKey", "expiration")


def _secret_text(data: Any) -> str:
    """The only answer that keeps key material: the new key pair, untrimmed, never logged."""
    if not isinstance(data, dict) or not data.get("privateKey"):
        raise GenError("upstream_error", "Result unknown: ConnectWise answered without a key pair. A new key pair may have been "
                       "created; check the member's API keys in ConnectWise first; do not run it again before that.", False, None, True)
    return _dump({k: data[k] for k in _SECRET_KEYS if data.get(k) is not None})


async def _write(table: Table, row: dict, args: dict, creds, settings, transport) -> str:
    path = fill_path(row, args)
    query_arg = args.get("query")
    conditions = None
    if _is_bulk_delete(row):
        query_arg, conditions = _bulk_conditions(table, row, query_arg)
    extra = _check_extra_query(row, query_arg)
    if conditions is not None:
        extra["conditions"] = conditions
    module = _module_of(row)
    if extra:
        path += "?" + urlencode(extra)
    kw: dict[str, Any] = {}
    if row["kind"] == "upload":
        if row["body"] is None:
            raise Refuse("This operation takes no body.")
        kw["data"], kw["files"], _ = _check_upload(args.get("body"))
        _refuse_withheld(kw["data"], module)
    else:
        body = _check_body(row, args.get("body"))
        if body is not None:
            _refuse_withheld_body(body, module, _body_shape(row))
            kw["json"] = body
    async with GeneratedClient(creds, settings, transport) as c:
        first = await c.write_once(row["method"], path, **kw)
        _not_done(row, first)
        if row["kind"] == SECRET_KIND:
            return _secret_text(first)
        after = row.get("after")
        if not after:
            return _multi_status(first, module) or _record_text(first, module)
        step_id = first.get("id") if isinstance(first, dict) else None
        if step_id is None:
            return _dump({"step1": _clean(first, module), "note": "Step 1 is done but gave no id, so step 2 was not run."})
        try:
            second = await c.write_once(after["method"], after["path"].replace("{id}", str(step_id)), json=after.get("body"))
        except GenError as exc:
            raise GenError(
                exc.code,
                f"Step 1 is done: {row['method']} {row['path']} succeeded with id {step_id}. Do not repeat step 1. "
                f"Step 2 ({after['method']} {after['path'].replace('{id}', str(step_id))}) failed: {_lower_first(exc.message)}",
                False, exc.status, exc.unclear,
            ) from exc
        return _dump({"step1": _clean(first, module), "step2": _clean(second, module)})


# ---- tools ---------------------------------------------------------------------------------------------------------

_P = {
    "entity": Annotated[str | None, Field(description="Record kind, e.g. tickets or tickets/notes (the path without ids). See the list in the tool description.")],
    "id": Annotated[Any, Field(description="Record id (whole number).")],
    "parent_id": Annotated[Any, Field(description="Id of the parent record for nested entities, e.g. the ticket of a note.")],
    "grandparent_id": Annotated[Any, Field(description="Id of the grandparent record for entities nested two levels.")],
    "path_args": Annotated[dict[str, Any] | None, Field(description='Other path parts by name, e.g. {"memberIdentifier": "jsmith"}.')],
    "query": Annotated[dict[str, Any] | None, Field(description="Other documented query parameters of the operation, by name (see describe).")],
    "describe": Annotated[bool, Field(description="True: return the parameters, body and fields of the entity; nothing is sent to ConnectWise.")],
    "conditions": Annotated[str | None, Field(description='Filter, e.g. status/name = "Open" and id > 5. Only fields of the record.')],
    "orderBy": Annotated[str | None, Field(description='Sort, e.g. "id desc".')],
    "fields": Annotated[str | None, Field(description="Comma separated fields to return, e.g. id,summary.")],
    "page": Annotated[Any, Field(description="Page number, from 1.")],
    "pageSize": Annotated[Any, Field(description=f"Rows per page, default {DEFAULT_PAGE_SIZE}, at most {MAX_PAGE_SIZE}.")],
    "pageId": Annotated[Any, Field(description="Cursor: id of the last row of the previous page (instead of page).")],
    "body": Annotated[Any, Field(description="Request body (see describe).")],
}
_COMMON = ("entity", "id", "parent_id", "grandparent_id", "path_args", "query", "describe")
_EXTRA = {
    "list": ("conditions", "orderBy", "fields", "page", "pageSize", "pageId"),
    "get": ("fields",),
    "count": ("conditions",),
    "search": ("body",),
    "download": (),
    "create": ("body",), "update": ("body",), "replace": ("body",), "action": ("body",), "upload": ("body",), "delete": ("body",), "secret": (),
}


def _signature(kind: str) -> list[inspect.Parameter]:
    sig = []
    for n in _COMMON + _EXTRA[kind]:
        default = False if n == "describe" else None
        sig.append(inspect.Parameter(n, inspect.Parameter.KEYWORD_ONLY, default=default, annotation=_P[n]))
    return sig


def _annotations(rows: list[dict]) -> ToolAnnotations:
    kind = rows[0]["kind"]
    if kind in READ_KINDS:
        return ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
    return ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=kind in ("update", "replace", "delete") or (rows[0]["cls"] == "high_risk" and kind != SECRET_KIND),
        idempotentHint=kind in ("replace", "delete"),
        openWorldHint=True,
    )


def _description(table: Table, name: str, rows: list[dict]) -> str:
    kind, variant = rows[0]["kind"], _variant(rows[0])
    module = rows[0]["module"]
    text = HELP[kind].format(m=module, mx=MAX_PAGE_SIZE, dl=DOWNLOAD_MAX_BYTES, ul=UPLOAD_MAX_BYTES)
    text += SUFFIX_NOTE.get(variant, "")
    if kind in WRITE_KINDS:
        notes = sorted({_side_effect(r) for r in rows} - {""})
        if notes:
            text += " Side effects: " + " ".join(notes[:6]) + (" See describe for each entity." if len(notes) > 1 else "")
    text += COMMON_NOTE + " Entities: " + _listed(table.entities(name)) + "."
    return text + (f" {MARK}" if UNTESTED is True or (UNTESTED and name in UNTESTED) else "")


def _make_fn(table: Table, name: str, rows: list[dict], settings: Settings, check_grant, transport):
    kind = rows[0]["kind"]
    is_read = kind in READ_KINDS

    async def fn(**kw):
        started = time.monotonic()
        outcome = "ok"
        try:
            if check_grant is None or check_grant(name) is not True:
                outcome = "unauthorized"
                return _err("unauthorized", "Explicit grant required")
            try:
                if kw.get("describe") is True:
                    return describe(table, name, kw.get("entity"), kw)
                row = select_row(table, name, kw.get("entity"), kw)
                creds = credentials.current()
                # arguments are checked before credentials so a refusal never depends on them
                if is_read:
                    await _prepare_read(table, row, kw)
                if creds is None:
                    outcome = "not_configured"
                    return _err("not_configured", "No ConnectWise credentials. Send the X-CW-* headers.")
                if is_read:
                    return await _read(table, row, kw, creds, settings, transport)
                return await _write(table, row, kw, creds, settings, transport)
            except Refuse as exc:
                outcome = "invalid_argument"
                return _err("invalid_argument", str(exc))
            except GenError as exc:
                outcome = exc.code
                message = exc.message
                if message.startswith("Not carried out:"):
                    message = "The change was not carried out:" + message[len("Not carried out:"):]
                return _err(exc.code, message, exc.retryable)
        except Exception:  # noqa: BLE001 - tools must never raise
            outcome = "upstream_error"
            log.exception("unexpected error in %s", name)
            if is_read:
                return _err("upstream_error", "Unexpected error while calling ConnectWise.", True)
            return _err("upstream_error", "Result unknown: unexpected error. The change may already have been carried out. "
                        "Check in ConnectWise first; do not run it again before that.")
        finally:
            log.info("tool=%s ms=%d outcome=%s", name, (time.monotonic() - started) * 1000, outcome)

    sig = _signature(kind)
    fn.__signature__ = inspect.Signature(sig, return_annotation=str)
    fn.__annotations__ = {p.name: p.annotation for p in sig} | {"return": str}
    fn.__name__ = name
    fn.__doc__ = name
    return fn


async def _prepare_read(table: Table, row: dict, kw: dict) -> None:
    """Run the argument checks of a read without sending anything (so a refusal needs no credentials)."""
    declared = {p["wire"] for p in row["params"] if p["loc"] == "query"}
    fill_path(row, kw)
    _check_extra_query(row, kw.get("query"))
    if row["kind"] == "search":
        _check_search_body(row, kw.get("body"), table.allowed_for)
    elif row["kind"] != "download":
        _query_checked(table, row, kw, declared)


def build_tools(settings: Settings, *, ops=None, fields=None, served=SERVED, check_grant=None, transport=None):
    """[(name, fn, description, annotations, meta)] for every tool whose rows are in `served`."""
    table = Table(list(_gops.OPS if ops is None else ops), dict(_gops.FIELDS if fields is None else fields), tuple(served))
    out = []
    for name, rows in sorted(table.tools.items()):
        meta = {"category": "generated", "tags": ["generated", rows[0]["cls"]], explicit.MARK: True}
        out.append((name, _make_fn(table, name, rows, settings, check_grant, transport),
                    _description(table, name, rows), _annotations(rows), meta))
    return out


def register(mcp, settings: Settings, *, check_grant=None, ops=None, fields=None, served=SERVED, transport=None) -> None:
    """Register the merged tools of `served` classes. Without check_grant nothing is registered (they are only ever shipped gated)."""
    if check_grant is None:
        return
    names = []
    for name, fn, description, annotations, meta in build_tools(
        settings, ops=ops, fields=fields, served=served, check_grant=check_grant, transport=transport
    ):
        G._add_tool(mcp, fn, name=name, description=description, annotations=annotations, meta=meta)
        names.append(name)
    explicit.install(mcp, names)
