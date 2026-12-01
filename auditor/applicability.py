"""Deterministic selection of criteria. The model classifies; code decides what gets tested.

`applies_when` in regulatory/criteria.json is a small AND-only expression over these facts:
  tier:high_risk | tier:prohibited | tier:limited_risk_art50 | role:<role>
  fria_required | financial_institution | third_party_provider | automated_decisions_on_individuals
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import get_args

from .guard import unique_json_fields
from .models import Classification, Role

FINANCIAL_INSTITUTION_TYPES = {
    "credit_institution", "bank", "insurer", "reinsurer", "investment_firm",
    "payment_institution", "e_money_institution", "pension_fund", "asset_manager",
}

CATALOGUE_PATH = Path(__file__).resolve().parent.parent / "regulatory" / "criteria.json"


SCOPE_FACTS = {
    "ai_system", "tier:high_risk", "tier:prohibited", "tier:limited_risk_art50",
    "fria_required", "financial_institution", "third_party_provider", "automated_decisions_on_individuals",
    *(f"role:{role}" for role in get_args(Role)),
}
VERIFICATION_STATUSES = {"unverified", "source-checked", "verified"}


class CatalogueError(ValueError):
    pass


def _is_iso_date(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def load_catalogue(path: Path = CATALOGUE_PATH) -> dict:
    try:
        catalogue = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_json_fields)
    except (OSError, UnicodeError, ValueError) as exc:
        raise CatalogueError("The criteria catalogue must be readable UTF-8 JSON.") from exc
    if not isinstance(catalogue, dict) or not isinstance(catalogue.get("criteria"), list) or not catalogue["criteria"]:
        raise CatalogueError("The criteria catalogue must contain a non-empty criteria list.")
    notes = catalogue.get("financial_sector_notes", [])
    if not isinstance(notes, list):
        raise CatalogueError("Financial-sector notes must be a list.")
    ids: set[str] = set()
    metadata = catalogue.get("_source_check")
    signoff = metadata.get("auditor_signoff") if isinstance(metadata, dict) else None
    signed = (
        isinstance(signoff, dict) and isinstance(signoff.get("name"), str)
        and bool(signoff["name"].strip()) and _is_iso_date(signoff.get("date"))
    )
    for entries, fields in (
        (catalogue["criteria"], ("framework", "title", "requirement", "good_evidence", "applies_from")),
        (notes, ("note",)),
    ):
        required = ("id", "reference", "applies_when", "verification_status", *fields)
        for index, row in enumerate(entries, start=1):
            if not isinstance(row, dict) or any(not isinstance(row.get(k), str) or not row[k].strip() for k in required):
                raise CatalogueError(f"Catalogue entry {index} has missing or invalid fields.")
            if row["id"] in ids:
                raise CatalogueError(f"Duplicate catalogue ID: {row['id']}")
            ids.add(row["id"])
            terms = set(row["applies_when"].split(" AND "))
            if not terms <= SCOPE_FACTS:
                raise CatalogueError(f"Unknown applicability term for {row['id']}.")
            status = row["verification_status"]
            if status not in VERIFICATION_STATUSES or (status == "verified" and not signed):
                raise CatalogueError(f"Invalid or unsigned verification status for {row['id']}.")
            if "applies_from" in fields and not _is_iso_date(row["applies_from"]):
                raise CatalogueError(f"Invalid application date for {row['id']}.")
    return catalogue


def facts(system: dict, classification: Classification) -> set[str]:
    f: set[str] = {"ai_system"}
    tiers = set(classification.tiers)
    if tiers & {"high_risk_annex_i", "high_risk_annex_iii"}:
        f.add("tier:high_risk")
    if "prohibited" in tiers:
        f.add("tier:prohibited")
    if "limited_risk_art50" in tiers:
        f.add("tier:limited_risk_art50")
    f.add(f"role:{system.get('role', classification.role)}")
    if classification.fria_required:
        f.add("fria_required")
    if str(system.get("organisation_type", "")).strip().lower() in FINANCIAL_INSTITUTION_TYPES:
        f.add("financial_institution")
    if (system.get("third_party_provider") or "").strip():
        f.add("third_party_provider")
    if system.get("personal_data") is True and system.get("automated_decisions_on_individuals") is True:
        f.add("automated_decisions_on_individuals")
    return f


def _matches(expr: str, fs: set[str]) -> bool:
    return set(expr.split(" AND ")) <= fs


def select(catalogue: dict, fs: set[str]) -> tuple[list[dict], list[dict]]:
    criteria = [c for c in catalogue["criteria"] if _matches(c["applies_when"], fs)]
    notes = [n for n in catalogue.get("financial_sector_notes", []) if _matches(n["applies_when"], fs)]
    return criteria, notes
