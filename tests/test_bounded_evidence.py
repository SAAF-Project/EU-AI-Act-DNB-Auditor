"""Synthetic cases for scope, evidence and deterministic verdict boundaries."""

import json

import pytest

from auditor import applicability
from auditor.models import Assessment, Classification, CriterionAssessment
from auditor.pipeline import InputError, load_input, run, verify_assessment
from auditor.report import render
from test_auditor import CRIT, META, _cls


QUOTE = "Staff completed the synthetic AI literacy workshop."


@pytest.fixture
def audit_folder(tmp_path):
    (tmp_path / "system.json").write_text(json.dumps({
        "id": "synthetic",
        "name": "Example tool",
        "organisation": "Example organisation",
        "organisation_type": "retailer",
        "role": "deployer",
        "intended_purpose": "Suggest internal text drafts.",
    }))
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "training.md").write_text(QUOTE)
    return tmp_path


class LocalModel:
    def __init__(self, **classification):
        self.classification = _cls(**{
            "tiers": ["minimal_risk"],
            "fria_required": False,
            "evidence_indicates_financial_institution": False,
            "evidence_indicates_personal_data": False,
            "evidence_indicates_automated_decisions": False,
            "evidence_indicates_third_party_provider": False,
            "triggers": [{"article": "Fixture classification", "trigger_quote": QUOTE}],
            **classification,
        })

    def call(self, system, user, schema):
        if schema is Classification:
            return self.classification, META
        return Assessment(assessments=[record("AIA-ART4")]), META


def record(criterion_id, status="met", quotes=(QUOTE,), gap=""):
    return CriterionAssessment(
        criterion_id=criterion_id, status=status, evidence_quotes=list(quotes), gap=gap, recommendation="",
    )


def test_documented_clear_draft_and_provenance(audit_folder):
    result = run(audit_folder, LocalModel())
    assert result.verdict == "NO GAPS DETECTED - requires auditor review"
    assert result.criteria[0].evidence_sources == {QUOTE: ["docs/training.md"]}
    assert result.criteria[0].verification_status
    report = render(result)
    assert "docs/training.md" in report and result.catalogue_sha256 in report


@pytest.mark.parametrize("changes", [
    {"triggers": []},
    {"triggers": [{"article": "Missing", "trigger_quote": "This sentence is absent from all of the documents."}]},
    {"uncertainty_flags": ["Essential classification fact was unconfirmed."]},
    {"tiers": []},
    {"role": "provider"},
    {"rationale": "   "},
])
def test_classification_uncertainty_prevents_green(audit_folder, changes):
    result = run(audit_folder, LocalModel(**changes))
    assert result.verdict == "INCONCLUSIVE"
    if "triggers" in changes:
        assert result.classification.triggers == []


def test_refused_document_prevents_green(audit_folder):
    (audit_folder / "docs" / "refused.md").write_bytes(b"\xff\xfe")
    result = run(audit_folder, LocalModel())
    assert result.verdict == "INCONCLUSIVE" and result.skipped == ["docs/refused.md: not valid UTF-8"]


def test_scope_manifest_cannot_substantiate_criterion(audit_folder):
    manifest = audit_folder / "system.json"
    system = json.loads(manifest.read_text())
    system["description"] = QUOTE
    manifest.write_text(json.dumps(system))
    (audit_folder / "docs" / "training.md").write_text("There is no training evidence in this synthetic test.")
    result = run(audit_folder, LocalModel())
    assert result.verdict == "GAPS FOUND"
    assert result.criteria[0].status == "not_evidenced" and result.criteria[0].evidence_sources == {}


@pytest.mark.parametrize(("field", "value"), [
    ("role", "invalid"), ("personal_data", "false"), ("automated_decisions_on_individuals", 0),
    ("organisation_type", []), ("name", "  "), ("third_party_provider", True), ("owner", []),
])
def test_invalid_manifest_refused(audit_folder, field, value):
    path = audit_folder / "system.json"
    system = json.loads(path.read_text())
    system[field] = value
    path.write_text(json.dumps(system))
    with pytest.raises(InputError, match=field):
        load_input(audit_folder)


def test_duplicate_manifest_key_refused(audit_folder):
    path = audit_folder / "system.json"
    path.write_text(path.read_text()[:-1] + ', "role": "provider"}')
    with pytest.raises(InputError, match="unique keys"):
        load_input(audit_folder)


def test_duplicate_and_unexpected_responses_cannot_be_favourable():
    raw = Assessment(assessments=[
        record(CRIT[0]["id"]), record(CRIT[0]["id"], "not_met"), record(CRIT[1]["id"]), record("other"),
    ])
    first, second = verify_assessment(raw, CRIT, {"a.md": QUOTE})
    assert [first.status, second.status] == ["inconclusive", "inconclusive"]
    assert any("more than one" in note for note in first.verifier_notes)
    assert any("unexpected" in note for note in second.verifier_notes)


@pytest.mark.parametrize(("status","quotes","gap","expected"), [
    ("not_applicable", (), "Model supplied a reason only.", "inconclusive"),
    ("not_applicable", (QUOTE,), "", "inconclusive"),
    ("not_applicable", (QUOTE,), "Documented reason for exclusion.", "not_applicable"),
    ("not_met", (), "Model asserts failure without evidence.", "not_evidenced"),
])
def test_exclusion_and_failure_require_grounding(status, quotes, gap, expected):
    raw = Assessment(assessments=[record(CRIT[0]["id"], status, quotes, gap)])
    assert verify_assessment(raw, CRIT[:1], {"a.md": QUOTE})[0].status == expected


@pytest.mark.parametrize(("field", "value", "message"), [
    ("id", "AIA-ART4", "Duplicate catalogue ID"),
    ("applies_when", "ai_system AND ", "Unknown applicability term"),
    ("applies_when", "missing_fact", "Unknown applicability term"),
    ("applies_from", "2026-02-30", "Invalid application date"),
    ("verification_status", "verified", "unsigned verification status"),
])
def test_catalogue_rejects_invalid_rows(tmp_path, field, value, message):
    catalogue = applicability.load_catalogue()
    catalogue["criteria"][1][field] = value
    path = tmp_path / "invalid-catalogue.json"
    path.write_text(json.dumps(catalogue))
    with pytest.raises(applicability.CatalogueError, match=message):
        applicability.load_catalogue(path)



def test_catalogue_does_not_treat_arbitrary_metadata_as_signoff(tmp_path):
    catalogue = applicability.load_catalogue()
    catalogue["criteria"][0]["verification_status"] = "verified"
    catalogue["_source_check"]["auditor_signoff"] = {"date": "2026-11-29"}
    path = tmp_path / "invalid-signoff.json"
    path.write_text(json.dumps(catalogue))
    with pytest.raises(applicability.CatalogueError, match="unsigned verification status"):
        applicability.load_catalogue(path)
