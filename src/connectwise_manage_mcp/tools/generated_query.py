"""Query whitelist for the merged ConnectWise tools.

ConnectWise lets a caller learn a value it may not read by filtering, sorting, counting or selecting on it. So a query is
never passed through: `conditions`, `orderBy` and `fields` are tokenised, every field name is checked against the allowed
fields of the record kind (withheld ones are not in that list), and the text sent upstream is rebuilt from the tokens.
Anything the tokeniser does not know (functions, comments, brackets around names, odd characters) is refused.
"""
import re
import unicodedata
import urllib.parse

MAX_LEN = 2000
MAX_SHOWN = 80
MAX_ORDER = 5
MAX_FIELDS = 60

_WS = re.compile(r"\s+")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z_][A-Za-z0-9_]*)*")
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?![\w.])")
_DATE = re.compile(r"\[[0-9TZ:+\-. ]*\]")
_OP = re.compile(r"!=|<>|<=|>=|=|<|>")
_CMP_WORDS = ("like", "contains", "in")
_LITERALS = ("true", "false", "null")


class Refused(ValueError):
    """The query names something that may not be used; the message says what is allowed."""


def allowed_map(spec: str | None) -> dict[str, str]:
    """{lower-case name: name} from a space separated FIELDS entry; `id` is always allowed."""
    out = {"id": "id"}
    for name in (spec or "").split():
        out[name.lower()] = name
    return out


def _shown(allowed: dict[str, str]) -> str:
    names = sorted(allowed.values())
    more = f" (and {len(names) - MAX_SHOWN} more)" if len(names) > MAX_SHOWN else ""
    return ", ".join(names[:MAX_SHOWN]) + more


def _refuse(what: str, label: str, allowed: dict[str, str], why: str) -> Refused:
    return Refused(f"{what} for '{label}': {why}. Allowed fields: {_shown(allowed)}.")


def _clean(text: object, what: str, label: str, allowed: dict[str, str]) -> str:
    if not isinstance(text, str):
        raise _refuse(what, label, allowed, "expected text")
    text = unicodedata.normalize("NFKC", text)
    if len(text) > MAX_LEN:
        raise _refuse(what, label, allowed, f"longer than {MAX_LEN} characters")
    if any(unicodedata.category(c).startswith("C") and c not in " \t\r\n" for c in text):
        raise _refuse(what, label, allowed, "control or invisible characters are not allowed")
    return text


_PCT = re.compile(r"%[0-9A-Fa-f]{2}")


def _pct_hides_danger(inner: str) -> bool:
    """True if percent-escapes in a value decode (even after repeated decoding) to a quote, backslash or control char.

    We send the value URL-encoded, so a literal `%` arrives upstream as `%25` and is decoded exactly once. A hop that
    decodes twice would turn `%2522` into `"`; so we decode up to three rounds and refuse if a dangerous character
    appears. Plain `%` (a `like` wildcard, `50%`) and `+` (we encode it as %2B) are left alone: they cannot form a quote.
    """
    cur = inner
    for _ in range(3):
        if not _PCT.search(cur):
            return False
        cur = urllib.parse.unquote(cur)
        if any(c in "\"'\\" or unicodedata.category(c).startswith("C") for c in cur):
            return True
    return False


def _string(text: str, i: int, what: str, label: str, allowed: dict[str, str]) -> tuple[str, int]:
    """Read a quoted string starting at i; returns (rebuilt double-quoted literal, end).

    ConnectWise's handling of backslash escapes is not something we can rely on, so a value is never escaped: a value
    holding a double quote or a backslash is refused outright (an escaped quote could otherwise end the string upstream
    and turn the rest of the text into live conditions). Apostrophes are kept: inside a double-quoted literal they are
    plain text. A single-quoted input may not contain an apostrophe (it would need an escape).
    """
    quote = text[i]
    j = i + 1
    while j < len(text):
        c = text[j]
        if c == quote:
            inner = text[i + 1 : j]
            if _pct_hides_danger(inner):
                raise _refuse(what, label, allowed, "percent-encoded quotes, backslashes or control characters are not allowed in a value")
            return '"' + inner + '"', j + 1
        if c == "\\" or c == '"':
            raise _refuse(
                what, label, allowed,
                "a value may not contain a double quote or a backslash; drop the character, or use like/contains on a shorter fragment",
            )
        if unicodedata.category(c).startswith("C"):
            raise _refuse(what, label, allowed, "control characters are not allowed in a value")
        j += 1
    raise _refuse(what, label, allowed, "unterminated string")


def refuse_child_conditions(value: object, label: str = "") -> None:
    """`childConditions` can filter on withheld child fields, so any non-empty value is refused."""
    if value not in (None, "") and not (isinstance(value, str) and not value.strip()):
        raise Refused(f"childConditions for '{label}' is not supported: it could filter on fields that are withheld. Use conditions.")


def refuse_custom_field_conditions(value: object, label: str = "") -> None:
    """`customFieldConditions` filters on custom fields, which are withheld, so any non-empty value is refused."""
    if value not in (None, "") and not (isinstance(value, str) and not value.strip()):
        raise Refused(f"customFieldConditions for '{label}' is not supported: custom fields are withheld.")


def _tokens(text: str, what: str, label: str, allowed: dict[str, str]) -> list[tuple[str, str]]:
    toks: list[tuple[str, str]] = []
    i = 0
    while i < len(text):
        c = text[i]
        if c.isspace():
            i += 1
            continue
        if c in "\"'":
            lit, end = _string(text, i, what, label, allowed)
            toks.append(("val", lit))
            i = end
            continue
        if not c.isascii():
            raise _refuse(what, label, allowed, "non-ASCII characters are only allowed inside quoted strings")
        if c == "[":
            m = _DATE.match(text, i)
            if not m:
                raise _refuse(what, label, allowed, "square brackets are for dates only")
            toks.append(("val", m.group()))
            i = m.end()
            continue
        if c in "(),":
            toks.append((c, c))
            i += 1
            continue
        m = _OP.match(text, i)
        if m:
            toks.append(("op", m.group()))
            i = m.end()
            continue
        m = _NUMBER.match(text, i)
        if m:
            toks.append(("val", m.group()))
            i = m.end()
            continue
        m = _IDENT.match(text, i)
        if m:
            word = m.group()
            if text[m.end() :].lstrip().startswith("(") and word.lower() not in _CMP_WORDS + ("and", "or", "not"):
                raise _refuse(what, label, allowed, "functions are not allowed")
            toks.append(("word", word))
            i = m.end()
            continue
        raise _refuse(what, label, allowed, f"character {c!r} is not allowed")
    return toks


class _Parser:
    def __init__(self, toks, allowed, label):
        self.t, self.i, self.allowed, self.label = toks, 0, allowed, label
        self.out: list[str] = []

    def fail(self, why: str):
        return _refuse("conditions", self.label, self.allowed, why)

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def take(self):
        tok = self.peek()
        self.i += 1
        return tok

    def is_word(self, *words):
        kind, val = self.peek()
        return kind == "word" and val.lower() in words

    def expr(self, depth=0):
        if depth > 8:
            raise self.fail("too deeply nested")
        self.term(depth)
        while self.is_word("and", "or"):
            self.out.append(self.take()[1].lower())
            self.term(depth)

    def term(self, depth):
        kind, _ = self.peek()
        if kind == "(":
            self.take()
            self.out.append("(")
            self.expr(depth + 1)
            if self.take()[0] != ")":
                raise self.fail("missing closing parenthesis")
            self.out.append(")")
            return
        if kind != "word":
            raise self.fail("expected a field name")
        raw = self.take()[1]
        field = self.allowed.get(raw.lower())
        if field is None or raw.lower() in _LITERALS:
            raise self.fail(f"field '{raw}' is not allowed")
        self.out.append(field)
        if self.is_word("not"):
            self.out.append("not")
            self.take()
            if not self.is_word(*_CMP_WORDS):
                raise self.fail("'not' must be followed by like, contains or in")
        kind, val = self.peek()
        if kind == "op":
            self.out.append(self.take()[1])
            self.value()
        elif self.is_word(*_CMP_WORDS):
            word = self.take()[1].lower()
            self.out.append(word)
            if word == "in":
                if self.take()[0] != "(":
                    raise self.fail("'in' needs a list in parentheses")
                vals = []
                while True:
                    start = len(self.out)
                    self.value()
                    vals.append(self.out.pop())
                    del self.out[start:]
                    kind = self.take()[0]
                    if kind == ")":
                        break
                    if kind != ",":
                        raise self.fail("bad list")
                self.out.append("(" + ", ".join(vals) + ")")
            else:
                self.value()
        else:
            raise self.fail("expected an operator after the field name")

    def value(self):
        kind, val = self.take()
        if kind == "val" or (kind == "word" and val.lower() in _LITERALS):
            self.out.append(val.lower() if kind == "word" else val)
            return
        raise self.fail("expected a value (string, number, [date], true, false or null)")


def check_conditions(text, allowed: dict[str, str], label: str) -> str:
    """Rebuilt, whitelisted `conditions` text."""
    text = _clean(text, "conditions", label, allowed)
    toks = _tokens(text, "conditions", label, allowed)
    if not toks:
        raise _refuse("conditions", label, allowed, "empty")
    p = _Parser(toks, allowed, label)
    p.expr()
    if p.i != len(toks):
        raise p.fail("unexpected text after the condition")
    out = ""
    for tok in p.out:
        out += tok if not out or out.endswith("(") or tok == ")" else " " + tok
    return out


def _names(text, what, label, allowed, limit) -> list[str]:
    text = _clean(text, what, label, allowed)
    parts = [x.strip() for x in text.split(",")]
    if not text.strip() or len(parts) > limit or any(not x for x in parts):
        raise _refuse(what, label, allowed, f"expected 1 to {limit} comma separated names")
    return parts


def check_order_by(text, allowed: dict[str, str], label: str) -> str:
    out = []
    for part in _names(text, "orderBy", label, allowed, MAX_ORDER):
        bits = part.split()
        if len(bits) not in (1, 2) or (len(bits) == 2 and bits[1].lower() not in ("asc", "desc")):
            raise _refuse("orderBy", label, allowed, f"'{part}' is not 'field [asc|desc]'")
        name = allowed.get(bits[0].lower()) if _IDENT.fullmatch(bits[0]) else None
        if name is None:
            raise _refuse("orderBy", label, allowed, f"field '{bits[0]}' is not allowed")
        out.append(name + (f" {bits[1].lower()}" if len(bits) == 2 else ""))
    return ", ".join(out)


def check_fields(text, allowed: dict[str, str], label: str) -> str:
    out = ["id"]
    for name in _names(text, "fields", label, allowed, MAX_FIELDS):
        canon = allowed.get(name.lower()) if _IDENT.fullmatch(name) else None
        if canon is None:
            raise _refuse("fields", label, allowed, f"field '{name}' is not allowed")
        if canon not in out:
            out.append(canon)
    return ",".join(out)
