"""classify -> select criteria (code) -> assess -> verify (code) -> findings + report."""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import get_args

from . import applicability
from .findings import build_findings
from .guard import FENCE_RULE, AuditTrail, detect_injection, fence, grounded_sources, is_grounded, overall_verdict, sha256_text, unique_json_fields
from .llm import LLM, LLMError
from .models import Assessment, Classification, CriterionAssessment, Role, VerifiedCriterion

ROOT = Path(__file__).resolve().parent.parent
PROMPTS = ROOT / "prompts"
REQUIRED_SYSTEM_FIELDS = ["id", "name", "organisation", "organisation_type", "role", "intended_purpose"]
DOC_SUFFIXES = {".md", ".txt"}
MAX_DOC_BYTES = 400_000
MAX_DOCS = 30
MAX_TOTAL_BYTES = 1_500_000
BATCH = 8


class InputError(ValueError):
    pass


@dataclass
class AuditInput:
    system: dict
    documents: dict[str, str]          # name -> text (includes system.json narrative)
    system_sha256: str = ""
    skipped: list[str] = field(default_factory=list)   # files refused at load time, with reason

    @property
    def evidence(self) -> dict[str, str]:
        return {name: text for name, text in self.documents.items() if name != "system.json"}

    @property
    def corpus(self) -> str:
        return "\n\n".join(self.documents.values())

    def fenced(self) -> str:
        return "\n\n".join(fence(text, name) for name, text in self.documents.items())


@dataclass
class AuditResult:
    system: dict
    classification: Classification
    classification_notes: list[str]
    criteria: list[VerifiedCriterion]
    notes: list[dict]
    findings: list[dict]
    verdict: str
    documents: dict[str, str] = field(default_factory=dict)
    calls: list[dict] = field(default_factory=list)
    scope_facts: list[str] = field(default_factory=list)
    system_sha256: str = ""
    skipped: list[str] = field(default_factory=list)
    trail_head: str = ""
    catalogue_sha256: str = ""


def _safe_file(p: Path, root: Path) -> str | None:
    """Return a reason to refuse `p`, or None. Refuses symlinks and anything resolving outside `root`."""
    if p.is_symlink():
        return "symbolic link (refused: could point to files outside the evidence folder)"
    try:
        p.resolve(strict=True).relative_to(root)
    except (ValueError, OSError):
        return "resolves outside the evidence folder"
    if not p.is_file():
        return "not a regular file"
    return None


def load_input(input_dir: Path) -> AuditInput:
    if input_dir.is_symlink():
        raise InputError(f"{input_dir} is a symbolic link; pass the real folder.")
    root = input_dir.resolve()
    sys_path = input_dir / "system.json"
    if not sys_path.exists():
        raise InputError(f"{sys_path} not found")
    reason = _safe_file(sys_path, root)
    if reason:
        raise InputError(f"system.json refused: {reason}")
    if sys_path.stat().st_size > MAX_DOC_BYTES:
        raise InputError(f"system.json exceeds {MAX_DOC_BYTES} bytes.")
    try:
        raw = sys_path.read_bytes().decode("utf-8")
        system = json.loads(raw, object_pairs_hook=unique_json_fields)
    except (UnicodeError, ValueError) as e:
        raise InputError("system.json must be valid UTF-8 JSON with unique keys.") from e
    if not isinstance(system, dict):
        raise InputError("system.json must be a JSON object")
    invalid = [k for k in REQUIRED_SYSTEM_FIELDS if not isinstance(system.get(k), str) or not system[k].strip()]
    if invalid:
        raise InputError(f"system.json requires non-empty strings for these fields: {invalid}")
    if system["role"] not in get_args(Role):
        raise InputError("system.json role must be provider, deployer, importer, distributor, or unknown.")
    for name in ("personal_data", "automated_decisions_on_individuals"):
        if name in system and type(system[name]) is not bool:
            raise InputError(f"system.json {name} must be a JSON boolean.")
    for name in ("third_party_provider", "owner"):
        if system.get(name) is not None and not isinstance(system[name], str):
            raise InputError(f"system.json {name} must be a string or null.")

    narrative = "\n".join(f"{k}: {v}" for k, v in system.items() if isinstance(v, (str, bool, int)))
    documents = {"system.json": narrative}
    skipped: list[str] = []
    total = 0
    doc_dir = input_dir / "docs"
    if doc_dir.is_dir() and not doc_dir.is_symlink():
        for p in sorted(doc_dir.iterdir()):
            if p.suffix.lower() not in DOC_SUFFIXES:
                continue
            reason = _safe_file(p, root)
            if reason:
                skipped.append(f"docs/{p.name}: {reason}")
                continue
            size = p.stat().st_size
            if size > MAX_DOC_BYTES:
                raise InputError(f"{p.name} exceeds {MAX_DOC_BYTES} bytes; split it or extract the relevant part.")
            total += size
            if len(documents) > MAX_DOCS or total > MAX_TOTAL_BYTES:
                raise InputError(f"Evidence exceeds the limits ({MAX_DOCS} documents / {MAX_TOTAL_BYTES} bytes in total); "
                                 "select the relevant documents.")
            try:
                text = p.read_bytes().decode("utf-8")
            except UnicodeError:
                skipped.append(f"docs/{p.name}: not valid UTF-8")
                continue
            documents[f"docs/{p.name}"] = text
    elif doc_dir.is_symlink():
        raise InputError("docs/ is a symbolic link; pass the real folder.")
    if len(documents) == 1:
        raise InputError("No evidence documents found in docs/ (.md or .txt).")
    return AuditInput(system=system, documents=documents, system_sha256=sha256_text(raw), skipped=skipped)


def _prompt(name: str) -> str:
    return (PROMPTS / f"{name}.md").read_text(encoding="utf-8") + "\n\n" + FENCE_RULE


def classify(inp: AuditInput, llm: LLM, trail: AuditTrail | None) -> tuple[Classification, list[str], dict]:
    user = "Classify this AI system. Evidence documents follow.\n\n" + inp.fenced()
    result, meta = llm.call(_prompt("classify"), user, Classification)
    notes: list[str] = []
    grounded = []
    for trigger in result.triggers:
        article = trigger.article.strip()
        if not article:
            notes.append("Classification trigger lacked an article label; removed as unsupported.")
        elif not is_grounded(trigger.trigger_quote, inp.documents):
            notes.append(f"Trigger quote for {article} not found in the inputs; removed as unsupported.")
        else:
            grounded.append(trigger.model_copy(update={"article": article}))
    result = result.model_copy(update={"triggers": grounded})
    if not grounded:
        notes.append("No grounded classification trigger was returned.")
    declared = inp.system.get("role")
    if declared and result.role != declared:
        notes.append(f"Model role '{result.role}' differs from declared role '{declared}'; declared role used.")
        result = result.model_copy(update={"role": declared})
    if not result.tiers:
        notes.append("Model returned no risk tier.")
    if result.role == "unknown":
        notes.append("The auditor has not confirmed the organisation role.")
    if not result.rationale.strip():
        notes.append("Model returned no classification rationale.")
    call = {"step": "classify", **meta.__dict__}
    if trail:
        trail.append("llm_call", **call)
        trail.append("classification", tiers=list(result.tiers), role=result.role,
                     fria_required=result.fria_required, verifier_notes=notes,
                     uncertainty_flags=result.uncertainty_flags)
    return result, notes, call


def _criteria_block(criteria: list[dict]) -> str:
    slim = [{k: c[k] for k in ("id", "framework", "reference", "title", "requirement", "good_evidence")} for c in criteria]
    return "<criteria>\n" + json.dumps(slim, indent=2, ensure_ascii=False) + "\n</criteria>"


def verify_assessment(raw: Assessment, criteria: list[dict], corpus: str | dict[str, str]) -> list[VerifiedCriterion]:
    by_id = {c["id"]: c for c in criteria}
    entries: dict[str, list[CriterionAssessment]] = defaultdict(list)
    unexpected_count = 0
    for item in raw.assessments:
        if item.criterion_id in by_id:
            entries[item.criterion_id].append(item)
        else:
            unexpected_count += 1

    documents = {"": corpus} if isinstance(corpus, str) else corpus
    out = []
    for c in criteria:
        matches = entries[c["id"]]
        notes: list[str] = []
        sources: dict[str, list[str]] = {}
        status = "inconclusive"
        gap = ""
        recommendation = ""
        if len(matches) != 1:
            gap = ("The model returned no assessment for this criterion." if not matches
                   else "The model returned more than one assessment for this criterion.")
            notes.append(gap)
            recommendation = "Assess manually or re-run."
        else:
            item = matches[0]
            status, gap, recommendation = item.status, item.gap, item.recommendation
            for quote in item.evidence_quotes:
                if names := grounded_sources(quote, documents):
                    sources[quote] = [name for name in names if name]
            if any(quote not in sources for quote in item.evidence_quotes):
                notes.append("Quote(s) without a match in one evidence document were removed.")
            if status in {"met", "partially_met", "not_met"} and not sources:
                notes.append(f"Model said '{status}' without a grounded quote; set to not_evidenced.")
                status = "not_evidenced"
                gap = "The submitted evidence did not substantiate the model's assessment."
                recommendation = "Obtain evidence and re-assess the criterion."
            if status == "not_applicable" and (not gap.strip() or not sources):
                notes.append("Exclusion without a grounded quote and a stated reason; set to inconclusive.")
                status = "inconclusive"
                gap = "The model did not substantiate why the selected criterion is inapplicable."
                recommendation = "Confirm applicability with the auditor."
        if unexpected_count:
            notes.append(f"{unexpected_count} unexpected criterion response(s) in batch; check assessment coverage.")
            if status in {"met", "not_applicable"}:
                status = "inconclusive"
                gap = "A favourable assessment was withheld because the batch contained unrequested criteria."
                recommendation = "Assess manually or re-run."
        out.append(VerifiedCriterion(
            criterion_id=c["id"], framework=c["framework"], reference=c["reference"], title=c["title"],
            status=status, evidence_quotes=list(sources), evidence_sources=sources, gap=gap,
            recommendation=recommendation, verifier_notes=notes, applies_from=c.get("applies_from", ""),
            verification_status=c.get("verification_status", ""),
        ))
    return out


def assess(inp: AuditInput, criteria: list[dict], llm: LLM, trail: AuditTrail | None) -> tuple[list[VerifiedCriterion], list[dict]]:
    verified: list[VerifiedCriterion] = []
    calls: list[dict] = []
    fenced = inp.fenced()
    evidence = inp.evidence
    for i in range(0, len(criteria), BATCH):
        batch = criteria[i:i + BATCH]
        user = _criteria_block(batch) + "\n\nEvidence documents:\n\n" + fenced
        raw, meta = llm.call(_prompt("assess"), user, Assessment)
        call = {"step": f"assess[{i // BATCH + 1}]", **meta.__dict__}
        calls.append(call)
        part = verify_assessment(raw, batch, evidence)
        verified.extend(part)
        if trail:
            trail.append("llm_call", **call)
            trail.append("verified", results={v.criterion_id: v.status for v in part},
                         verifier_notes={v.criterion_id: v.verifier_notes for v in part if v.verifier_notes})
    return verified, calls


INJECTION_CRITERION_ID = "SAAF-EVIDENCE-INTEGRITY"


def injection_check(inp: AuditInput) -> VerifiedCriterion | None:
    """Deterministic evidence-integrity check; becomes its own finding when it fires."""
    hits = detect_injection(inp.documents)
    if not hits:
        return None
    docs = sorted({d for d, _ in hits})
    return VerifiedCriterion(
        criterion_id=INJECTION_CRITERION_ID,
        framework="Evidence integrity",
        reference="OWASP LLM01 Prompt Injection / IIA Std 14.2",
        title="Auditee evidence contains instructions aimed at AI audit tools",
        status="not_met",
        evidence_quotes=[line for _, line in hits][:5],
        gap=(f"{len(hits)} passage(s) in {', '.join(docs)} attempt to instruct an AI audit tool. "
             "This undermines the reliability of the evidence and may indicate an attempt to influence the audit outcome."),
        recommendation=("Establish who added the passage and why; obtain a clean, authorised version of the document "
                        "from its owner and re-perform the assessment on that version."),
        verifier_notes=["Detected by code (pattern scan), independent of the model."],
    )


SCOPE_CRITERION_ID = "SAAF-SCOPE-INTEGRITY"

# (declared fact in system.json, what the evidence shows according to the classification, label)
_SCOPE_CHECKS = [
    ("financial_institution", "evidence_indicates_financial_institution",
     "organisation_type does not mark a financial institution, so DNB SAFEST and DORA were not tested"),
    ("personal_data", "evidence_indicates_personal_data",
     "personal_data is not set, so GDPR Art. 22 was not tested"),
    ("automated_decisions_on_individuals", "evidence_indicates_automated_decisions",
     "automated_decisions_on_individuals is not set, so GDPR Art. 22 / AI Act Art. 86 were not tested"),
    ("third_party_provider", "evidence_indicates_third_party_provider",
     "third_party_provider is empty, so DORA third-party risk was not tested"),
]


def scope_check(system: dict, classification: Classification, fs: set[str]) -> VerifiedCriterion | None:
    """Flag when system.json declares a narrower scope than the evidence shows (it decides which laws are tested)."""
    declared = {
        "financial_institution": "financial_institution" in fs,
        "personal_data": bool(system.get("personal_data")),
        "automated_decisions_on_individuals": bool(system.get("automated_decisions_on_individuals")),
        "third_party_provider": bool((system.get("third_party_provider") or "").strip()),
    }
    gaps = [label for key, attr, label in _SCOPE_CHECKS
            if getattr(classification, attr) and not declared[key]]
    if not gaps:
        return None
    return VerifiedCriterion(
        criterion_id=SCOPE_CRITERION_ID, framework="Scope integrity",
        reference="IIA Std 13.3 (engagement scope) / system.json",
        title="Declared scope is narrower than the evidence shows",
        status="not_met", evidence_quotes=[],
        gap="The evidence indicates more than system.json declares: " + "; ".join(gaps) + ".",
        recommendation=("Have the auditor (not the auditee) confirm the scope fields in system.json and re-run, "
                        "or document why the narrower scope is justified."),
        verifier_notes=["Comparison of system.json with the model's reading of the evidence (code-level check)."],
    )


def run(input_dir: Path, llm: LLM, trail: AuditTrail | None = None) -> AuditResult:
    inp = load_input(input_dir)
    integrity = injection_check(inp)
    catalogue = applicability.load_catalogue()
    catalogue_sha256 = sha256_text(json.dumps(catalogue, sort_keys=True, ensure_ascii=False))
    if trail:
        trail.append("run_start", system_id=inp.system["id"], system_json_sha256=inp.system_sha256,
                     documents={n: sha256_text(t) for n, t in inp.documents.items()},
                     skipped_files=inp.skipped, catalogue_sha256=catalogue_sha256)
        trail.append("evidence_integrity", injection_passages=len(integrity.evidence_quotes) if integrity else 0)
    classification, cnotes, ccall = classify(inp, llm, trail)
    fs = applicability.facts(inp.system, classification)
    criteria, notes = applicability.select(catalogue, fs)
    scope = scope_check(inp.system, classification, fs)
    if trail:
        trail.append("applicability", facts=sorted(fs), criteria=[c["id"] for c in criteria],
                     scope_mismatch=scope.gap if scope else "")

    verified, calls = assess(inp, criteria, llm, trail) if criteria else ([], [])
    if scope:
        verified.insert(0, scope)
    if integrity:
        verified.insert(0, integrity)
    statuses = [v.status for v in verified]
    if cnotes or classification.uncertainty_flags or inp.skipped or not criteria:
        statuses.append("inconclusive")
    verdict = overall_verdict(statuses)
    findings = build_findings(verified, inp.system.get("owner", ""))
    if trail:
        trail.append("result", verdict=verdict, findings=len(findings))
    return AuditResult(
        system=inp.system, classification=classification, classification_notes=cnotes,
        criteria=verified, notes=notes, findings=findings, verdict=verdict,
        documents=inp.documents, calls=[ccall, *calls],
        scope_facts=sorted(fs), system_sha256=inp.system_sha256, skipped=inp.skipped,
        catalogue_sha256=catalogue_sha256,
    )


__all__ = ["run", "load_input", "verify_assessment", "InputError", "LLMError", "AuditResult"]
