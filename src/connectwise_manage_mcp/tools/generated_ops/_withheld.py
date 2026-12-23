"""What the generated ConnectWise tools never return and never let a query name.

DROP_PATTERN / DROP_FIELDS apply to every record kind (response keys, and the allowed field lists in FIELDS).
DROP_BY_MODULE holds exact names that are only sensitive in one module (generic names such as `amount` or `total`);
they are left out of that module's FIELDS and must be dropped from that module's answers too.
"""
import re

_EXEMPT = r"costing[-_]?method"
_PARTS = (
    # secrets, keys, certificates
    r"pass[-_]?(word|wd|phrase|code)(?![-_]?email)", r"pwd", r"secret", r"token(?!s$)", r"api[-_]?key", r"credential",
    r"private[-_]?key", r"public[-_]?key", r"licen[cs]e[-_]?key", r"encryption[-_]?key", r"hash[-_]?value",
    r"idp[-_]?certificate", r"certificate", r"thumbprint", r"saml",
    # costs, rates, margins, pay
    r"cost", r"margin(?!(left|right|top|bottom)$)", r"hourly[-_]?(rate|cost)", r"comp[-_]?hourly[-_]?rate",
    r"employee[-_]?comp[-_]?rate", r"comp[-_]?limit", r"comp[-_]?not[-_]?exceed", r"overage[-_]?rate", r"^rate$", r"markup", r"commission", r"salary", r"pay[-_]?rate",
    r"reimbursement[-_]?rate", r"sub[-_]?billing[-_]?amount", r"roi$",
    # member personal data and logins
    r"home[-_]?(email|phone|extension)", r"birth[-_]?day", r"licen[cs]e[-_]?class", r"tax[-_]?id(entifier)?$",
    r"employee[-_]?identifi?er", r"hire[-_]?date", r"payroll[-_]?xref", r"last[-_]?login", r"mobile[-_]?(email|phone|extension|guid)",
    r"ldap", r"sso[-_]?(user[-_]?id|client[-_]?id|settings)", r"^photo$", r"^vendor[-_]?number$",
    r"(global[-_]?login|integrator[-_]?login)[-_]?(user[-_]?name)?$",
    r"(n[-_]?able|continuum[-_]?api|level[-_]?api|corelytics|reporting)[-_]?user[-_]?name$",
    r"^(gender|anniversary|married[-_]?flag|children[-_]?flag|children|significant[-_]?other|school|security[-_]?identifier)$",
    r"^sub[-_]?(email|phone|contact)$", r"^user[-_]?name$", r"^client[-_]?id$",
    # remote login links, accounting and database details
    r"remote[-_]?link", r"management[-_]?link", r"account[-_]?number", r"credit[-_]?account", r"payment[-_]?account",
    r"^(segment|cogs)\d+$", r"business[-_]?number", r"sql[-_]?server", r"database[-_]?name",
    # custom and user defined fields, tracking query strings
    r"user[-_]?defined[-_]?field", r"^custom[-_]?(fields?|note|text)$", r"^query[-_]?string$",
)
DROP_PATTERN = r"(?s)^(?!(?:" + _EXEMPT + r")$).*?(" + "|".join(_PARTS) + ")"
DROP_FIELDS = ("customFields", "userDefinedFields", "userDefinedFieldValues", "customField", "customNote", "customText")

DROP_BY_MODULE = {
    "company": ("questions", "username", "login"),
    "configurations": ("value",),
    "expense": (
        "amount", "invoiceAmount", "billAmount", "agreementAmount", "total", "multiplier", "maxAmount", "taxes", "fileURL",
        "oldValue", "newValue", "value", "message",
    ),
    "project": (
        "budgetHours", "budgetAnalysis", "budgetFlag", "estimatedExpenseRevenue", "estimatedProductRevenue",
        "estimatedTimeRevenue", "revenueActual", "revenueBilled", "revenueEstimate", "revenueUnbilled", "billingAmount",
        "poAmount", "downpayment", "billingRateType",
    ),
    "time": (
        "agreementAmount", "agreementAdjustment", "adjustment", "extendedInvoiceAmount", "billableAmount", "nonBillableAmt",
        "agreementAmountCovered", "agreementAdjustmentFirm", "agreementAdjustmentTotal", "invoiceAdjustmentFirm",
        "invoiceAdjustmentTotal",
    ),
}

# Rate-like response keys (billingRate, rate, ratePerHour) are never returned and never offered to a query; the plain
# classification and tax fields below are not prices.
_RATE_KEY = re.compile(r"(?:^|_)[Rr]ates?(?:[A-Z_]|$)|[a-z]Rates?(?:[A-Z_]|$)")
_RATE_OK = re.compile(r"^(?:rateType|taxRate|level(?:One|Two|Three|Four|Five|Six)Rate)$", re.IGNORECASE)

_RX = re.compile(DROP_PATTERN, re.IGNORECASE)
_EXACT = frozenset(n.lower() for n in DROP_FIELDS)


def withheld(name: str, module: str | None = None) -> bool:
    """True when `name` (or any part of an `a/b` field name) is never returned or queryable."""
    # `module` may name several ("company+configurations": configuration records inside another module)
    extra = frozenset(n.lower() for m in (module or "").lower().split("+") for n in DROP_BY_MODULE.get(m, ()))
    return any(p.lower() in _EXACT or p.lower() in extra or _RX.search(p) for p in [name, *name.split("/")])


def rate_like(name: str) -> bool:
    """True for a rate-like key (or a part of an `a/b` name) that is not one of the exempt non-price names."""
    return any(_RATE_KEY.search(p) and not _RATE_OK.match(p) for p in [name, *name.split("/")])


def withheld_read(name: str, module: str | None = None) -> bool:
    """`withheld` plus the rate-like keys: what a read answer drops and what FIELDS leaves out."""
    return withheld(name, module) or rate_like(name)
