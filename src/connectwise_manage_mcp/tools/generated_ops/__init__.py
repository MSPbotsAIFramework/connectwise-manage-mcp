"""Rows of the spec-generated ConnectWise Manage tools: one file per module next to this one (company.py, service.py, ...).

Each module file is written by /work/in/scripts-cw/gen_cw.py and defines OPS (rows) and FIELDS (the fields a query on a
record kind may name, withheld ones left out). This package collects every module file it finds, so adding a module
touches no shared file. With no module file present the tables are empty.
"""
import importlib
import pkgutil

SPEC_VERSION = "connectwise-manage-2026.11"
# Every tool built from these rows is untested against a live account.
UNTESTED = True
# Response keys never returned and names a query may not use: see _withheld.py (global pattern, exact names, per-module lists).
from ._withheld import DROP_BY_MODULE, DROP_FIELDS, DROP_PATTERN, rate_like, withheld, withheld_read  # noqa: E402,F401

OPS: list[dict] = []
FIELDS: dict[str, str] = {}
for _m in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
    _mod = importlib.import_module(f"{__name__}.{_m.name}")
    OPS.extend(getattr(_mod, "OPS", ()))
    for _k, _v in getattr(_mod, "FIELDS", {}).items():
        # a record kind that appears in two modules may only offer the names both allow
        FIELDS[_k] = " ".join(n for n in _v.split() if n in FIELDS[_k].split()) if _k in FIELDS else _v
