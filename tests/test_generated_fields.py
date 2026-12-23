"""No generated FIELDS list may offer a withheld name, and queries naming one are refused."""
import importlib
import pkgutil

import pytest

from connectwise_manage_mcp.tools import generated_ops as GO
from connectwise_manage_mcp.tools import generated_query as Q
from connectwise_manage_mcp.tools.generated_ops import _withheld as W

MODULES = sorted(m.name for m in pkgutil.iter_modules(GO.__path__) if not m.name.startswith("_"))

# Names that must be withheld in every module, and the module lists that must be.
GLOBAL = [
    "password", "portalPassword", "token", "clientSecret", "privateKey", "licenseKey", "encryptionKey", "cost", "unitCost",
    "hourlyRate", "hourlyCost", "overageRate", "rate", "margin", "budgetGrossMargin", "markupPercentage", "commissionPercent",
    "taxIdentifier", "taxId", "homeEmail", "homePhone", "birthDay", "licenseClass", "userDefinedField1", "userDefinedField10",
    "userDefinedFieldValues", "customFields", "customNote", "customText", "budgetROI", "actualROI", "queryString",
    "segment1", "cogs10", "accountNumber", "creditAccount", "businessNumber", "sqlServerName", "databaseName", "ldapUserName",
    "ssoUserId", "employeeIdentifer", "hireDate", "payrollXref", "lastLogin", "mobileEmail", "mobilePhone", "mobileExtension",
    "samlIdpCertificate", "samlCertificateName", "subBillingAmount", "reimbursementRate", "integratorLogin", "remoteLink",
    "managementLink", "mobileGuid", "globalLoginUsername", "nAbleUsername", "gender", "subEmail",
]
READABLE = [  # must stay usable
    "officeEmail", "officePhone", "defaultEmail", "validPasswordEmailSubject", "invalidPasswordEmailBody", "taxRate",
    "costingMethod", "unitPrice", "summary", "identifier", "name",
]


def _module_tables():
    for m in MODULES:
        mod = importlib.import_module(f"{GO.__name__}.{m}")
        yield m, getattr(mod, "FIELDS", {})


def test_modules_found():
    assert len(MODULES) == 13 and "zz_manual" in MODULES  # 12 modules plus the hand-written rows


@pytest.mark.parametrize("name", GLOBAL)
def test_global_names_withheld(name):
    assert W.withheld(name)


@pytest.mark.parametrize("name", READABLE)
def test_useful_names_kept(name):
    assert not W.withheld(name)


@pytest.mark.parametrize("module", MODULES)
def test_no_field_list_offers_a_withheld_name(module):
    fields = dict(_module_tables())[module]
    for schema, spec in fields.items():
        for name in spec.split():
            assert not W.withheld(name, module), (module, schema, name)


def test_merged_fields_hold_no_withheld_name():
    for schema, spec in GO.FIELDS.items():
        for name in spec.split():
            assert not GO.withheld(name), (schema, name)
            assert not W.__dict__["_RX"].search(name), (schema, name)


def test_module_lists_are_applied():
    for module, names in W.DROP_BY_MODULE.items():
        for n in names:
            assert W.withheld(n, module)
    assert not W.withheld("amount", "finance") and W.withheld("amount", "expense")


def _all_cases():
    out = [(g, "") for g in GLOBAL]
    out += [(n, m) for m, names in W.DROP_BY_MODULE.items() for n in names]
    return out


def _allowed_for(module):
    """The union of the allowed fields of the record kinds of a module (a worst case for a query)."""
    names = set()
    for spec in dict(_module_tables()).get(module, {}).values():
        names.update(spec.split())
    return Q.allowed_map(" ".join(sorted(names)) or "id")


@pytest.mark.parametrize("name,module", _all_cases())
def test_query_refuses_withheld_name(name, module):
    allowed = _allowed_for(module) if module else Q.allowed_map(" ".join(sorted({n for _, t in _module_tables() for s in t.values() for n in s.split()})))
    assert name.lower() not in allowed
    for text in (f"{name} > 1", f"id = 1 and {name} = 2", f"{name} in (1)", f"{name} like \"a\""):
        with pytest.raises(Q.Refused):  # conditions, and the same text of a count or search body
            Q.check_conditions(text, allowed, "t")
    with pytest.raises(Q.Refused):
        Q.check_order_by(f"{name} desc", allowed, "t")
    with pytest.raises(Q.Refused):
        Q.check_fields(f"id,{name}", allowed, "t")


def test_a_sub_field_of_a_withheld_name_is_refused():
    allowed = Q.allowed_map("id company company/id")
    for name in ("company/cost", "company/password"):
        with pytest.raises(Q.Refused):
            Q.check_conditions(f"{name} > 1", allowed, "t")
