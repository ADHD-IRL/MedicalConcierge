"""Allergy cross-check: does anything on the current list match a recorded
allergy, directly or through a well-known drug class?

Deliberately simple and loud. A match here is a prompt to confirm with the
pharmacist, not a diagnosis - a listed "penicillin" allergy with amoxicillin
on the list may be an old, mild, already-discussed reaction. But that is
exactly the conversation worth having, so every match is surfaced as major.
"""

from __future__ import annotations

import re

from app.schemas import (
    Finding,
    FindingCategory,
    FindingSeverity,
    HealthProfile,
    NormalizedRecord,
)

# Allergy word -> members that share the reaction risk. Conservative and
# limited to classes where cross-reactivity is standard pharmacy teaching.
_CLASSES: dict[str, tuple[str, ...]] = {
    "penicillin": ("penicillin", "amoxicillin", "ampicillin", "dicloxacillin",
                   "nafcillin", "oxacillin", "piperacillin"),
    "sulfa": ("sulfamethoxazole", "sulfasalazine", "sulfadiazine"),
    "sulfonamide": ("sulfamethoxazole", "sulfasalazine", "sulfadiazine"),
    "nsaid": ("ibuprofen", "naproxen", "diclofenac", "celecoxib", "meloxicam",
              "indomethacin", "ketorolac", "aspirin", "etodolac", "nabumetone"),
    "aspirin": ("aspirin",),
    "cephalosporin": ("cephalexin", "cefuroxime", "cefdinir", "ceftriaxone",
                      "cefazolin", "cefadroxil", "cefpodoxime"),
    "statin": ("atorvastatin", "simvastatin", "rosuvastatin", "pravastatin",
               "lovastatin", "pitavastatin", "fluvastatin"),
    "ace inhibitor": ("lisinopril", "enalapril", "ramipril", "benazepril",
                      "quinapril", "captopril", "fosinopril", "perindopril"),
    "opioid": ("codeine", "morphine", "oxycodone", "hydrocodone", "tramadol",
               "hydromorphone", "fentanyl", "tapentadol", "methadone"),
    "codeine": ("codeine",),
    "fluoroquinolone": ("ciprofloxacin", "levofloxacin", "moxifloxacin", "ofloxacin"),
    "macrolide": ("azithromycin", "clarithromycin", "erythromycin"),
    "tetracycline": ("tetracycline", "doxycycline", "minocycline"),
    "iodine": ("iodine", "potassium iodide", "kelp"),
    "shellfish": ("glucosamine", "chitosan"),  # supplement sourcing, low-certainty
}


def _norm(text: str | None) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower()).strip()


def _record_names(r: NormalizedRecord) -> list[str]:
    return [n for n in (
        _norm(r.normalization.canonical_name),
        _norm(r.normalization.ingredient_name),
        _norm(r.extracted.name_as_written),
    ) if n]


def _contains_word(haystack: str, needle: str) -> bool:
    return bool(needle) and re.search(rf"\b{re.escape(needle)}", haystack) is not None


def _targets(substance: str) -> tuple[list[str], bool]:
    """Names to look for, and whether this came from a class (vs. a direct name)."""
    s = _norm(substance)
    for key, members in _CLASSES.items():
        if _contains_word(s, key) or _contains_word(s, key + "s"):
            return [s, *members], True
    return [s], False


def allergy_findings(profile: HealthProfile, records: list[NormalizedRecord]) -> list[Finding]:
    findings: list[Finding] = []
    for allergy in profile.allergies:
        targets, is_class = _targets(allergy.substance)
        for r in records:
            names = _record_names(r)
            hit = next((t for t in targets for n in names if _contains_word(n, t)), None)
            if not hit:
                continue
            display = r.normalization.canonical_name or r.extracted.name_as_written
            reaction = f" (recorded reaction: {allergy.reaction})" if allergy.reaction else ""
            if is_class and hit != _norm(allergy.substance):
                how = f"{display} belongs to a group that can cross-react with {allergy.substance}"
            else:
                how = f"{display} matches the recorded allergy to {allergy.substance}"
            findings.append(Finding(
                rule_id=f"allergy:{_norm(allergy.substance)}:{r.id}",
                severity=FindingSeverity.major,
                category=FindingCategory.allergy,
                title=f"Listed allergy: {allergy.substance} - check {display}",
                involved=[display, f"Allergy: {allergy.substance}"],
                involved_record_ids=[r.id],
                explanation=f"{how}{reaction}. It may already have been discussed and "
                            "judged safe, but it is worth confirming.",
                recommendation="Ask your pharmacist or prescriber to confirm this is OK for "
                               "you before your next dose if you're unsure. Don't stop a "
                               "prescribed medicine without talking to them.",
                evidence_note="Matched against your recorded allergies by name and common "
                              "drug-class membership.",
                reading_confidence=r.overall_confidence,
                needs_record_review=r.needs_review,
            ))
    return findings
