"""Pydantic models shared across ingestion, normalization, agents, and storage."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field


class RecordKind(str, Enum):
    medicine = "medicine"
    supplement = "supplement"


class SourceType(str, Enum):
    bottle_label = "bottle_label"
    handwritten_note = "handwritten_note"
    printed_document = "printed_document"
    pdf_page = "pdf_page"
    other = "other"


class ExtractedItem(BaseModel):
    """One medication or supplement mention as read directly off a document,
    before any normalization. Produced by the multimodal extractor."""

    raw_text: str = Field(..., description="Verbatim text as it appears on the source.")
    name_as_written: str = Field(..., description="The drug/supplement name as written.")
    kind: RecordKind = Field(
        RecordKind.medicine,
        description="Model-assigned classification: prescription/OTC medicine vs "
        "dietary supplement/vitamin/mineral/herbal product.",
    )
    dosage: str | None = Field(None, description="e.g. '500 mg', '10 mcg'.")
    form: str | None = Field(None, description="e.g. tablet, capsule, liquid, patch.")
    route: str | None = Field(None, description="e.g. oral, topical, injection.")
    frequency: str | None = Field(None, description="e.g. 'twice daily', 'as needed'.")
    prescriber_or_source: str | None = Field(
        None, description="Doctor name, pharmacy, or document source if legible."
    )
    date_documented: str | None = Field(
        None, description="Date on the document if legible, ISO format if determinable."
    )
    source_type: SourceType = SourceType.other
    extraction_confidence: float = Field(
        ..., ge=0.0, le=1.0, description="Model's confidence it read this correctly."
    )
    ambiguities: list[str] = Field(
        default_factory=list,
        description="Notes on anything unclear, crossed out, or guessed.",
    )


class RxNormMatch(BaseModel):
    rxcui: str | None = None
    canonical_name: str | None = None
    ingredient_rxcui: str | None = Field(
        None, description="RxCUI of the underlying ingredient (TTY=IN) - brand and "
        "generic forms of the same drug share this, which is what de-duplicates them."
    )
    ingredient_name: str | None = None
    match_score: float = Field(0.0, ge=0.0, le=100.0)
    normalization_confidence: float = Field(0.0, ge=0.0, le=1.0)
    source: str = Field("rxnorm", description="Which normalization source matched.")


class NormalizedRecord(BaseModel):
    """A fully processed medication or supplement record: extraction + normalization
    combined, ready for storage and downstream cross-checking agents."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    kind: RecordKind
    extracted: ExtractedItem
    normalization: RxNormMatch
    overall_confidence: float = Field(..., ge=0.0, le=1.0)
    needs_review: bool = False
    created_at: datetime = Field(default_factory=datetime.utcnow)
    source_filename: str | None = None

    @classmethod
    def build(
        cls,
        kind: RecordKind,
        extracted: ExtractedItem,
        normalization: RxNormMatch,
        review_threshold: float = 0.6,
        source_filename: str | None = None,
    ) -> "NormalizedRecord":
        overall = extracted.extraction_confidence * normalization.normalization_confidence
        return cls(
            kind=kind,
            extracted=extracted,
            normalization=normalization,
            overall_confidence=round(overall, 4),
            needs_review=overall < review_threshold,
            source_filename=source_filename,
        )


class LabFlag(str, Enum):
    normal = "normal"
    high = "high"
    low = "low"
    critical = "critical"
    unknown = "unknown"


class LabResult(BaseModel):
    """One laboratory value read off a document.

    Values stay strings: lab reports carry units, inequalities ('<0.01'),
    and qualitative results ('negative') that a float cannot hold, and
    silently coercing them is how a tool ends up confidently wrong about a
    number. The panel reads them as written, the way a clinician would."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str = Field(..., description="Test name as written, e.g. 'INR', 'eGFR', 'ALT'.")
    value: str = Field(..., description="Result as written, including inequalities.")
    unit: str | None = None
    reference_range: str | None = Field(None, description="e.g. '0.8-1.2', as printed.")
    flag: LabFlag = LabFlag.unknown
    collected_date: str | None = Field(None, description="ISO date if determinable.")
    panel_name: str | None = Field(None, description="e.g. 'CMP', 'CBC', if grouped.")
    source_filename: str = ""
    extraction_confidence: float = Field(1.0, ge=0.0, le=1.0)
    needs_review: bool = False
    ambiguities: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=datetime.utcnow)

    @property
    def display(self) -> str:
        parts = [self.value]
        if self.unit:
            parts.append(self.unit)
        return " ".join(parts)


class IngestResponse(BaseModel):
    filename: str
    kind: RecordKind | None = Field(
        None, description="Unset for unified ingestion - each record carries its own kind."
    )
    records: list[NormalizedRecord]
    labs: list[LabResult] = Field(default_factory=list)


class ItemStatus(str, Enum):
    active = "active"
    stopped = "stopped"


class MedListItem(BaseModel):
    """One entry on the curated medication/supplement list - the living,
    user-editable 'what I actually take' record, distinct from the raw
    ingested documents it was built from."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    kind: RecordKind
    name: str
    canonical_name: str | None = None
    rxcui: str | None = None
    ingredient_rxcui: str | None = None
    ingredient_name: str | None = None
    dosage: str | None = None
    frequency: str | None = None
    status: ItemStatus = ItemStatus.active
    notes: str | None = None
    purpose: str | None = Field(
        None, description="What it's taken for, in the person's own words "
        "(e.g. 'blood pressure'). Not checked against anything.")
    prescriber: str | None = Field(
        None, description="Who prescribed it, as the person entered it. Overrides the "
        "prescriber read off the source document.")
    source_record_id: str | None = Field(
        None, description="Ingested record this item was created from, if any."
    )
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class ListHistoryEvent(BaseModel):
    """Append-only audit trail entry. Every change to the list - creation,
    edit, stop/restart, re-sighting in a new document - lands here and is
    never modified or deleted."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    item_id: str
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    action: str  # created | updated | stopped | reactivated | observed
    detail: str
    item_snapshot: MedListItem


class SymptomReport(BaseModel):
    """Something the person described about how they feel, in their own words.
    Kept as part of the record so it reaches the clinician summary, whether or
    not the panel run that it was written for finished."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    text: str = ""
    name: str | None = Field(None, description="Short label that groups entries into a series, e.g. 'Fatigue'.")
    severity: int | None = Field(None, ge=0, le=10, description="0 = gone, 10 = worst imaginable.")
    onset: str | None = Field(None, description="When it started, as the person put it (ISO date if picked).")
    created_at: datetime = Field(default_factory=datetime.utcnow)
    panel_headline: str | None = None

    @property
    def label(self) -> str:
        return (self.name or self.text or "Symptom").strip()


class Visit(BaseModel):
    """A visit with the person's own clinician. Marking one snapshots the list
    and the findings, so the next "since your last visit" summary has a fixed
    point to compare against."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    date: str = Field(..., max_length=10, description="ISO date of the visit.")
    clinician: str | None = Field(None, max_length=160)
    note: str | None = Field(None, max_length=600)
    created_at: datetime = Field(default_factory=datetime.utcnow)
    baseline_id: str | None = None
    finding_keys: list[str] = Field(default_factory=list)


class OutsideCareKind(str, Enum):
    other_doctor = "other_doctor"
    urgent_care = "urgent_care"
    er = "er"
    hospital = "hospital"


OUTSIDE_CARE_LABELS = {
    OutsideCareKind.other_doctor: "Other doctor",
    OutsideCareKind.urgent_care: "Urgent care",
    OutsideCareKind.er: "ER visit",
    OutsideCareKind.hospital: "Hospital stay",
}


class CareCheckin(BaseModel):
    """The monthly "seen anyone else?" answer. A recorded "no" matters: it
    tells a clinician that silence means nothing happened, not nobody asked."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    created_at: datetime = Field(default_factory=datetime.utcnow)
    saw_someone: bool
    kinds: list[OutsideCareKind] = Field(default_factory=list, max_length=4)
    when: str | None = Field(None, max_length=40)
    where: str | None = Field(None, max_length=160)
    note: str | None = Field(None, max_length=600)

    @property
    def label(self) -> str:
        kinds = ", ".join(OUTSIDE_CARE_LABELS[k] for k in self.kinds) or "Saw another clinician"
        return kinds + (f" - {self.where}" if self.where else "")


class Allergy(BaseModel):
    substance: str = Field(..., min_length=1, max_length=200)
    reaction: str | None = Field(None, max_length=300)
    severity: str | None = Field(None, max_length=40)  # mild | moderate | severe | unknown


class Condition(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    since: str | None = Field(None, max_length=40)
    notes: str | None = Field(None, max_length=300)


class EmergencyContact(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    relationship: str | None = Field(None, max_length=60)
    phone: str | None = Field(None, max_length=40)


class HealthProfile(BaseModel):
    """Who the record is about, and the facts a clinician or paramedic checks
    first. `no_known_allergies` is separate from an empty allergy list:
    "none" and "nobody has asked" are different answers."""

    full_name: str | None = Field(None, max_length=120)
    date_of_birth: str | None = Field(None, max_length=20)
    allergies: list[Allergy] = Field(default_factory=list, max_length=50)
    no_known_allergies: bool = False
    conditions: list[Condition] = Field(default_factory=list, max_length=60)
    emergency_contacts: list[EmergencyContact] = Field(default_factory=list, max_length=6)
    primary_clinician: str | None = Field(None, max_length=160)
    pharmacy: str | None = Field(None, max_length=160)
    other_info: str | None = Field(
        None, max_length=600,
        description="Anything a responder must know: implanted devices, advance directive, language.",
    )
    updated_at: datetime | None = None

    @property
    def allergy_status(self) -> str:
        if self.allergies:
            return "listed"
        return "none" if self.no_known_allergies else "unknown"


class Baseline(BaseModel):
    """A named snapshot of the entire list at a point in time. The first one
    ('Original baseline') is created automatically; the user can set a new
    one whenever their regimen is confirmed correct."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    created_at: datetime = Field(default_factory=datetime.utcnow)
    items: list[MedListItem]


class FieldChange(BaseModel):
    field: str
    before: str | None
    after: str | None


class ChangedItem(BaseModel):
    item: MedListItem
    changes: list[FieldChange]


class BaselineDiff(BaseModel):
    baseline_id: str
    baseline_name: str
    baseline_created_at: datetime
    added: list[MedListItem]
    stopped: list[MedListItem]
    changed: list[ChangedItem]
    unchanged_count: int


class FindingSeverity(str, Enum):
    major = "major"
    moderate = "moderate"
    info = "info"


class FindingCategory(str, Enum):
    drug_drug = "drug_drug"
    drug_supplement = "drug_supplement"
    supplement_supplement = "supplement_supplement"
    duplicate = "duplicate"
    depletion = "depletion"
    allergy = "allergy"


class Finding(BaseModel):
    """One screening result: a potential interaction, duplication, or
    nutrient-depletion recommendation derived from the current record set.

    Findings are always framed as discussion points for the user's doctor or
    pharmacist, never as instructions to change medication."""

    rule_id: str
    severity: FindingSeverity
    category: FindingCategory
    title: str
    involved: list[str] = Field(..., description="Display names of the records involved.")
    involved_record_ids: list[str]
    explanation: str = Field(..., description="Plain-language why/mechanism.")
    recommendation: str = Field(..., description="Suggested next step, discussion-framed.")
    evidence_note: str = Field(
        "Well-documented interaction (built-in reference list).",
        description="Where this rule comes from.",
    )
    reading_confidence: float = Field(
        ..., ge=0.0, le=1.0,
        description="Lowest overall_confidence among involved records - if the "
        "underlying reading is shaky, so is the finding.",
    )
    needs_record_review: bool = Field(
        False, description="True if any involved record is itself flagged needs_review."
    )
