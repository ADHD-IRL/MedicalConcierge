from __future__ import annotations

import asyncio
import csv
import io
import datetime as _dt
import json
from datetime import date, datetime

import anthropic
from fastapi import APIRouter, HTTPException, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from app.agents.common import TYPED_LIST_SOURCE, make_rxnorm_client, process_document, process_text
from app.config import get_settings
from app.export.front_sheet import FrontSheetData, build_card_pdf
from app.export.pdf_report import build_archive_pdf, build_panel_pdf, build_pdf
from app.interactions.engine import evaluate
from app.ingestion.file_loader import UnsupportedFileType
from app.ingestion.multimodal_extractor import MAX_TEXT_CHARS, ExtractionTruncated
from app.normalization import suggest as name_suggest
from app.normalization import supplement_terms
from app.assistant import engine as assistant_engine
from app.assistant.schemas import AssistantTurn, Role
from app import preflight as preflight_checks
from app.panel import engine as panel_engine
from app.panel import observations as panel_observations
from app.panel.llm import PanelUnavailable
from app.panel.registry import load_registry
from app.panel.schemas import ObservationStatus
from app import between_visits, people
from app.interactions.allergy import allergy_findings
from app.schemas import (
    CareCheckin,
    HealthProfile,
    OutsideCareKind,
    Visit,
    IngestResponse,
    MedListItem,
    RecordKind,
    SourceType,
    SymptomReport,
)
from app.storage.med_list import EDITABLE_FIELDS, MedListStore, item_to_record
from app.storage.store import RecordStore
from app.storage.db import database_target, is_postgres

router = APIRouter()

MAX_UPLOAD_BYTES = 30_000_000  # sanity cap; images are downscaled after this gate


def _store_target() -> str:
    """Where this request's records live.

    The main record uses the configured target: the Postgres URL if one is
    set, otherwise the main SQLite file. Another person uses their own
    SQLite file.

    Per-person records arrived after this Postgres support was written, and
    are still SQLite-only. Falling through to the configured target would
    write a second person's records into the main person's database, so that
    combination is refused here instead of quietly mixing two people's health
    records together.
    """
    target = database_target()
    person_id = people.active_id()
    if person_id == people.MAIN_ID:
        return target
    if is_postgres(target):
        raise HTTPException(
            status_code=501,
            detail=(
                "Records for a second person are not supported on Postgres yet. "
                "Each person is kept in their own SQLite database."
            ),
        )
    return people.db_path_for(person_id)


def get_store() -> RecordStore:
    return RecordStore(_store_target())


def get_list_store() -> MedListStore:
    return MedListStore(_store_target())


def _findings(records=None):
    """Interaction screen plus the allergy cross-check, allergy matches first."""
    records = _screening_records() if records is None else records
    return allergy_findings(get_list_store().get_profile(), records) + evaluate(records)


def _records_as_items(records) -> list[MedListItem]:
    """Before a curated list exists, show raw records in item form."""
    return [
        MedListItem(
            kind=r.kind,
            name=r.extracted.name_as_written,
            canonical_name=r.normalization.canonical_name,
            ingredient_name=r.normalization.ingredient_name,
            dosage=r.extracted.dosage,
            frequency=r.extracted.frequency,
            source_record_id=r.id,
        )
        for r in records
    ]

def _screening_records():
    """Findings and the doctor PDF run off the curated list when it has
    entries (so stopping a medicine on screen clears its warnings); before
    the list exists they fall back to raw ingested records."""
    list_store = get_list_store()
    items = list_store.list_items()
    if items:
        from app.schemas import ItemStatus

        return [item_to_record(i) for i in items if i.status == ItemStatus.active]
    return get_store().list_all()


async def _run_ingest(file: UploadFile):
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"That file is {len(data) / 1_000_000:.0f} MB - the limit is "
            f"{MAX_UPLOAD_BYTES // 1_000_000} MB. A photo or a smaller PDF works best.",
        )
    try:
        result = await _read_safely(process_document(file.filename, data))
    except UnsupportedFileType as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _save_ingested(file.filename, result)


async def _read_safely(work):
    """Runs one extraction and turns the reading service's failures into
    messages a person can act on."""
    try:
        return await work
    except ExtractionTruncated as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except anthropic.RequestTooLargeError as exc:
        raise HTTPException(
            status_code=413,
            detail="This document is too large to read in one pass even after "
            "compression. Try splitting the PDF into smaller parts.",
        ) from exc
    except anthropic.APIError as exc:
        raise HTTPException(
            status_code=502,
            detail="The document-reading service returned an error: "
            f"{getattr(exc, 'message', str(exc))[:300]}",
        ) from exc


def _save_ingested(filename: str, result) -> IngestResponse:
    store = get_store()
    store.save_all(result.records)
    store.save_labs(result.labs)
    get_list_store().sync_from_records(result.records)
    return IngestResponse(filename=filename, records=result.records, labs=result.labs)


class TextIngest(BaseModel):
    text: str = Field(..., max_length=MAX_TEXT_CHARS)


@router.post("/ingest/text", response_model=IngestResponse)
async def ingest_text(body: TextIngest):
    """A medicine list the person pasted (from a patient portal, a pharmacy
    message) or dictated with the phone keyboard's microphone. Read by the
    same extraction and RxNorm matching as an uploaded document."""
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Paste or say a list first.")
    result = await _read_safely(process_text(text))
    return _save_ingested(TYPED_LIST_SOURCE, result)


@router.get("/drugs/suggest")
async def drug_suggest(q: str = ""):
    """Name suggestions for the "Add a medicine" box."""
    return await name_suggest.suggest(get_settings().rxnorm_base_url, q[:80])


@router.get("/preflight")
def preflight(check_network: bool = True):
    """The same startup checks the launcher runs, over HTTP.

    `check_network=false` skips the outbound calls, for when the caller only
    wants to know whether a key is configured at all."""
    report = preflight_checks.run(check_network=check_network)
    return {
        "ok": report.ok,
        "degraded": report.degraded,
        "available_models": report.available_models,
        "checks": [
            {"name": c.name, "ok": c.ok, "detail": c.detail, "fix": c.fix, "fatal": c.fatal}
            for c in report.checks
        ],
    }


@router.get("/health")
def health():
    settings = get_settings()
    return {
        "ok": True,
        "anthropic_key_configured": bool(settings.anthropic_api_key.strip()),
    }


@router.post("/ingest/document", response_model=IngestResponse)
async def ingest_document(file: UploadFile):
    """Unified ingestion: one pass extracts medicines AND supplements, and the
    model classifies each item's kind and source type from the page itself."""
    return await _run_ingest(file)


# Back-compat aliases: kind/source_type hints are no longer needed - the
# unified pass classifies every item itself.
@router.post("/ingest/medicine", response_model=IngestResponse)
async def ingest_medicine(file: UploadFile, source_type: SourceType = SourceType.other):
    return await _run_ingest(file)


@router.post("/ingest/supplement", response_model=IngestResponse)
async def ingest_supplement(file: UploadFile, source_type: SourceType = SourceType.other):
    return await _run_ingest(file)


@router.get("/records")
def list_records(kind: RecordKind | None = None):
    store = get_store()
    records = store.list_all(kind=kind.value if kind else None)
    return {"records": [r.model_dump(mode="json") for r in records]}


@router.get("/labs")
def list_labs():
    """Lab values read off uploaded documents. The panel reasons about kidney
    and liver function, anticoagulation, and thyroid levels, and without these
    several of its experts can only state what they are assuming."""
    labs = get_store().list_labs()
    return {"labs": [lab.model_dump(mode="json") for lab in labs]}


@router.get("/findings")
def list_findings():
    findings = _findings()
    return {"findings": [f.model_dump(mode="json") for f in findings]}


# --- SME panel ----------------------------------------------------------------


@router.get("/panel/roster")
def panel_roster():
    """Who could be in the room, and what each would push back on. Shown so
    the panel's composition is inspectable rather than a black box."""
    registry = load_registry()
    return {
        "version": registry.version,
        "disclaimer": registry.disclaimer,
        "house_rules": list(registry.house_rules),
        "rounds": registry.protocol["rounds"],
        "agents": [
            {
                "id": a.id, "name": a.name, "panel": a.panel, "discipline": a.discipline,
                "stance": a.stance, "bias_watch": a.bias_watch, "concedes_when": a.concedes_when,
                "challenges": list(a.typically_challenges), "governance": a.is_governance,
            }
            for a in registry.agents.values()
        ],
    }


@router.get("/panel/latest")
def latest_panel_review():
    """The most recent completed review, so it survives a page reload."""
    review = get_list_store().latest_panel_review()
    return {"review": review.model_dump(mode="json") if review else None}


@router.get("/panel/pdf")
def panel_pdf():
    """The panel's questions and unresolved disagreements, to hand over at an
    appointment."""
    store = get_list_store()
    review = store.latest_panel_review()
    if review is None:
        raise HTTPException(status_code=404, detail="No panel review yet - convene the panel first.")

    pdf_bytes = build_panel_pdf(review, store.list_items(), get_store().list_labs())
    filename = f"panel_review_{review.created_at.date().isoformat()}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# --- conversational assistant ------------------------------------------------


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)


def _record_for_assistant():
    store, list_store = get_store(), get_list_store()
    return {
        "items": list_store.list_items(),
        "labs": store.list_labs(),
        "history": list_store.history(),
        "observations": list_store.list_observations(),
        "findings": _findings(),
        "review": list_store.latest_panel_review(),
    }


@router.get("/chat")
def chat_history():
    return {"turns": [t.model_dump(mode="json") for t in get_list_store().chat_history()]}


@router.delete("/chat")
def clear_chat():
    get_list_store().clear_chat()
    return {"ok": True}


@router.post("/chat")
async def chat(request: ChatRequest):
    """One conversational turn, grounded in the person's own record.

    Returns structured content - answer, citations, proposed actions - rather
    than rendered markup, so a native client can present each part natively.
    See docs/APP_ROADMAP.md."""

    settings = get_settings()
    if not settings.anthropic_api_key.strip():
        raise HTTPException(
            status_code=503,
            detail="The assistant needs an Anthropic API key. Add one to backend/.env.",
        )

    store = get_list_store()
    user_turn = AssistantTurn(role=Role.user, text=request.message.strip())
    store.save_chat_turn(user_turn)

    try:
        reply = await assistant_engine.answer(
            request.message, prior=store.chat_history()[:-1], **_record_for_assistant()
        )
    except anthropic.APIError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"The assistant could not reach the model: "
            f"{getattr(exc, 'message', str(exc))[:200]}",
        ) from exc

    store.save_chat_turn(reply)
    return {"turn": reply.model_dump(mode="json")}


@router.post("/chat/actions/{action_id}/apply")
def apply_chat_action(action_id: str):
    """Apply one proposed record change, after the person confirmed it.

    Nothing the assistant proposes takes effect without this call: a misheard
    sentence silently editing a medication list is precisely the failure this
    app exists to prevent."""

    store = get_list_store()
    for turn in reversed(store.chat_history()):
        for action in turn.actions:
            if action.id != action_id:
                continue
            if action.applied:
                raise HTTPException(status_code=409, detail="That change was already applied.")

            detail = _apply_action(store, action)
            action.applied = True
            store.save_chat_turn(turn)
            return {"ok": True, "detail": detail,
                    "action": action.model_dump(mode="json")}

    raise HTTPException(status_code=404, detail="No such proposed change.")


def _apply_action(store: MedListStore, action) -> str:
    from app.assistant.schemas import ActionKind
    from app.panel.schemas import ObservationStatus

    if action.kind is ActionKind.add_item:
        payload = action.payload
        item = store.add_item(MedListItem(
            kind=RecordKind(payload.get("kind", "medicine")),
            name=payload["name"],
            dosage=payload.get("dosage"),
            frequency=payload.get("frequency"),
            notes=payload.get("notes"),
            purpose=(payload.get("purpose") or "").strip()[:160] or None,
        ))
        return f"Added {item.name} to your list."

    if action.kind is ActionKind.update_item:
        fields = {k: v for k, v in action.payload.items() if k in EDITABLE_FIELDS}
        if isinstance(fields.get("purpose"), str):
            fields["purpose"] = fields["purpose"].strip()[:160]
        if not fields:
            raise HTTPException(status_code=400, detail="Nothing to change in that update.")
        item = store.update_item(action.target_id, fields)
        if item is None:
            raise HTTPException(status_code=404, detail="That item is no longer on your list.")
        return f"Updated {item.canonical_name or item.name}."

    if action.kind is ActionKind.stop_item:
        item = store.update_item(action.target_id, {"status": "stopped"})
        if item is None:
            raise HTTPException(status_code=404, detail="That item is no longer on your list.")
        return f"Marked {item.canonical_name or item.name} as stopped."

    if action.kind is ActionKind.answer_observation:
        observation = store.get_observation(action.target_id)
        if observation is None:
            raise HTTPException(status_code=404, detail="That question is no longer open.")
        observation.answer = action.payload.get("answer", "").strip()
        observation.status = ObservationStatus.answered
        observation.answered_at = datetime.utcnow()
        store.update_observation(observation)
        return "Recorded your answer to the panel's open question."

    raise HTTPException(status_code=400, detail="Unsupported change.")


@router.get("/observations")
def list_observations():
    """What the panel said would settle its open questions, and what the
    person has since found out."""
    tracked = get_list_store().list_observations()
    return {"observations": [o.model_dump(mode="json") for o in tracked]}


class AnswerRequest(BaseModel):
    answer: str = Field(..., min_length=1, max_length=2000)


@router.post("/observations/{observation_id}/answer")
def answer_observation(observation_id: str, request: AnswerRequest):
    """Record what the person found out. The next panel run reads it as
    established fact, and any expert whose concede-when condition it meets is
    asked to concede explicitly."""
    store = get_list_store()
    observation = store.get_observation(observation_id)
    if observation is None:
        raise HTTPException(status_code=404, detail="No such observation.")

    observation.answer = request.answer.strip()
    observation.status = ObservationStatus.answered
    observation.answered_at = datetime.utcnow()
    store.update_observation(observation)
    return {"observation": observation.model_dump(mode="json")}


@router.post("/observations/{observation_id}/dismiss")
def dismiss_observation(observation_id: str):
    """Not applicable, or not worth chasing. Keeps it out of future runs
    without pretending it was answered."""
    store = get_list_store()
    observation = store.get_observation(observation_id)
    if observation is None:
        raise HTTPException(status_code=404, detail="No such observation.")

    observation.status = ObservationStatus.dismissed
    store.update_observation(observation)
    return {"observation": observation.model_dump(mode="json")}


class PanelRequest(BaseModel):
    note: str = Field("", max_length=4000)
    # A symptom already saved from the log: the run attaches its headline to
    # that entry instead of saving the note as a new one.
    symptom_id: str | None = None


@router.post("/panel")
async def run_panel(request: PanelRequest):
    """Runs the eight-round panel over the current list, streaming progress as
    server-sent events. The last event carries the finished review.

    Streaming rather than one long response because the run takes a while and
    watching the room fill in is most of what makes it legible."""

    settings = get_settings()
    if not settings.enable_panel:
        raise HTTPException(status_code=503, detail="The expert panel is turned off.")
    if not settings.anthropic_api_key.strip():
        raise HTTPException(
            status_code=503,
            detail="The expert panel needs an Anthropic API key. Add one to backend/.env.",
        )

    list_store = get_list_store()
    store = get_store()
    items = list_store.list_items()
    records = store.list_all()  # real extraction confidence, for the record auditor
    findings = _findings()
    labs = store.list_labs()
    prior = list_store.list_observations()
    answered = panel_observations.answered(prior)

    # What the person described goes into their record for the clinician
    # summary before the run starts, so it is kept even if the run fails.
    symptom = list_store.get_symptom(request.symptom_id) if request.symptom_id else None
    if symptom is None and request.note.strip():
        symptom = list_store.add_symptom(SymptomReport(text=request.note.strip()))

    async def stream():
        queue: asyncio.Queue = asyncio.Queue()

        async def runner():
            try:
                review = await panel_engine.run_panel(
                    items, records, findings, request.note, queue.put_nowait,
                    labs=labs, answered=answered,
                )
                if not review.halted:
                    list_store.save_panel_review(review)
                    # Turn this review's open questions into things the person
                    # can go and answer, which is what makes the next run
                    # converge rather than repeat.
                    list_store.save_observations(panel_observations.derive(review, prior))
                    if symptom is not None:
                        list_store.set_symptom_headline(symptom.id, review.headline)
                await queue.put({"type": "review", "review": review.model_dump(mode="json")})
            except PanelUnavailable as exc:
                await queue.put({"type": "error", "message": str(exc)})
            except anthropic.APIError as exc:
                await queue.put({"type": "error", "message": f"The model API failed: {exc}"})
            except Exception as exc:  # noqa: BLE001 - the stream must always close cleanly
                await queue.put({"type": "error", "message": str(exc)})
            finally:
                await queue.put(None)

        task = asyncio.create_task(runner())
        try:
            while (event := await queue.get()) is not None:
                yield f"data: {json.dumps(event, default=str)}\n\n"
        finally:
            task.cancel()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- family profiles -----------------------------------------------------------


class PersonRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)


def _people_payload():
    store = people.PeopleStore()
    active = people.active_id()
    return {"people": [p.as_dict(active) for p in store.list()], "active": active}


@router.get("/people")
def list_people():
    return _people_payload()


@router.post("/people")
def add_person(body: PersonRequest, response: Response):
    person = people.PeopleStore().create(body.name.strip())
    _select(response, person.id)
    people.current_person.set(person.id)
    return _people_payload()


@router.patch("/people/{person_id}")
def rename_person(person_id: str, body: PersonRequest):
    store = people.PeopleStore()
    if store.get(person_id) is None:
        raise HTTPException(status_code=404, detail="No such person.")
    store.rename(person_id, body.name.strip())
    return _people_payload()


@router.post("/people/{person_id}/select")
def select_person(person_id: str, response: Response):
    if people.PeopleStore().get(person_id) is None:
        raise HTTPException(status_code=404, detail="No such person.")
    _select(response, person_id)
    people.current_person.set(person_id)
    return _people_payload()


def _select(response: Response, person_id: str) -> None:
    # Per device: which person this browser is looking at. Not a secret - the
    # sign-in cookie is what grants access - but kept same-site like it.
    response.set_cookie(people.COOKIE, person_id, max_age=400 * 24 * 3600,
                        samesite="strict", httponly=False, path="/")


# --- backups ------------------------------------------------------------------


@router.get("/backup/status")
def backup_status():
    from app import backup

    st = backup.status()
    return {
        "configured": st.configured,
        "count": st.count,
        "last_at": st.last_at.isoformat() if st.last_at else None,
        # Set when these backups do not apply at all, so the page can say why
        # instead of showing "no backups yet" and leaving it at that.
        "unsupported": st.unsupported,
    }


# --- health profile -------------------------------------------------------------


@router.get("/profile")
def get_profile():
    profile = get_list_store().get_profile()
    return {"profile": profile.model_dump(mode="json"), "allergy_status": profile.allergy_status}


@router.put("/profile")
def put_profile(body: HealthProfile):
    profile = get_list_store().save_profile(body)
    return {"profile": profile.model_dump(mode="json"), "allergy_status": profile.allergy_status}


# --- symptom reports -----------------------------------------------------------


class SymptomRequest(BaseModel):
    text: str = Field("", max_length=4000)
    name: str | None = Field(None, max_length=80)
    severity: int | None = Field(None, ge=0, le=10)
    onset: str | None = Field(None, max_length=40)


@router.get("/symptoms")
def list_symptoms():
    return {"symptoms": [s.model_dump(mode="json") for s in get_list_store().list_symptoms()]}


@router.post("/symptoms")
def add_symptom(body: SymptomRequest):
    """Save a symptom to the record without running the panel."""
    text = body.text.strip()
    name = (body.name or "").strip() or None
    if not text and not name:
        raise HTTPException(status_code=422, detail="Describe the symptom first.")
    report = get_list_store().add_symptom(SymptomReport(
        text=text, name=name, severity=body.severity, onset=(body.onset or "").strip() or None))
    return {"symptom": report.model_dump(mode="json")}


@router.delete("/symptoms/{symptom_id}")
def delete_symptom(symptom_id: str):
    if not get_list_store().delete_symptom(symptom_id):
        raise HTTPException(status_code=404, detail="No such symptom.")
    return {"deleted": symptom_id}


# --- curated medication/supplement list --------------------------------------


class NewItemRequest(BaseModel):
    kind: RecordKind
    name: str = Field(..., min_length=1, max_length=200)
    dosage: str | None = None
    frequency: str | None = None
    notes: str | None = None
    purpose: str | None = Field(None, max_length=160)
    prescriber: str | None = Field(None, max_length=160)


class ItemUpdateRequest(BaseModel):
    name: str | None = None
    dosage: str | None = None
    frequency: str | None = None
    notes: str | None = None
    purpose: str | None = Field(None, max_length=160)
    prescriber: str | None = Field(None, max_length=160)
    status: str | None = Field(None, pattern="^(active|stopped)$")


class NewBaselineRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)


@router.get("/list")
def get_med_list():
    store = get_list_store()
    items = store.list_items()
    by_id = {r.id: r for r in get_store().list_all()}
    profile = store.get_profile()
    usual = between_visits.usual_prescriber(profile, items, by_id)
    prescribers, outside = {}, {}
    for i in items:
        who = between_visits.prescriber_of(i, by_id)
        if who:
            prescribers[i.id] = who
        reason = between_visits.outside_reason(i, by_id, profile, usual)
        if reason:
            outside[i.id] = reason
    return {
        "items": [i.model_dump(mode="json") for i in items],
        "prescribers": prescribers,
        "outside": outside,
        "usual_prescriber": usual,
        "baselines": [
            {"id": b.id, "name": b.name, "created_at": b.created_at.isoformat(),
             "item_count": len(b.items)}
            for b in store.list_baselines()
        ],
    }


@router.post("/list/items")
async def add_list_item(body: NewItemRequest):
    # Manual entries get the same normalization as ingested ones so the
    # screening engine can match them against interaction rules.
    match = await make_rxnorm_client().find_best_match(body.name)
    if body.kind == RecordKind.supplement and match.match_score < 50:
        local = supplement_terms.lookup(body.name)
        if local is not None:
            match = local

    item = MedListItem(
        kind=body.kind,
        name=body.name.strip(),
        canonical_name=match.canonical_name,
        rxcui=match.rxcui,
        ingredient_rxcui=match.ingredient_rxcui,
        ingredient_name=match.ingredient_name,
        dosage=body.dosage,
        frequency=body.frequency,
        notes=body.notes,
        purpose=(body.purpose or "").strip() or None,
        prescriber=(body.prescriber or "").strip() or None,
    )
    get_list_store().add_item(item)
    return item.model_dump(mode="json")


@router.patch("/list/items/{item_id}")
def update_list_item(item_id: str, body: ItemUpdateRequest):
    updates = {f: getattr(body, f) for f in EDITABLE_FIELDS if getattr(body, f) is not None}
    try:
        item = get_list_store().update_item(item_id, updates)
    except KeyError:
        raise HTTPException(status_code=404, detail="No such list item.")
    return item.model_dump(mode="json")


@router.get("/list/history")
def list_history(item_id: str | None = None):
    events = get_list_store().history(item_id=item_id)
    return {"events": [e.model_dump(mode="json") for e in events]}


@router.post("/baselines")
def create_baseline(body: NewBaselineRequest):
    baseline = get_list_store().create_baseline(body.name.strip())
    return {"id": baseline.id, "name": baseline.name,
            "created_at": baseline.created_at.isoformat(), "item_count": len(baseline.items)}


@router.get("/list/compare/{baseline_id}")
def compare_baseline(baseline_id: str):
    try:
        diff = get_list_store().compare_to_baseline(baseline_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="No such baseline.")
    return diff.model_dump(mode="json")


# --- visits and the between-visit check-in ------------------------------------


def since_last_visit_summary() -> dict:
    list_store = get_list_store()
    records = get_store().list_all()
    screening = _screening_records()
    visits = list_store.list_visits()
    diff = None
    if visits and visits[0].baseline_id:
        try:
            diff = list_store.compare_to_baseline(visits[0].baseline_id)
        except KeyError:
            diff = None
    return between_visits.build_summary(
        profile=list_store.get_profile(),
        items=list_store.list_items(),
        records=records,
        history=list_store.history(),
        visits=visits,
        baseline_diff=diff,
        checkins=list_store.list_checkins(),
        findings=_findings(screening),
        symptoms=list_store.list_symptoms(),
    )


class VisitRequest(BaseModel):
    date: _dt.date | None = None
    clinician: str | None = Field(None, max_length=160)
    note: str | None = Field(None, max_length=600)


class CheckinRequest(BaseModel):
    saw_someone: bool
    kinds: list[OutsideCareKind] = Field(default_factory=list, max_length=4)
    when: str | None = Field(None, max_length=40)
    where: str | None = Field(None, max_length=160)
    note: str | None = Field(None, max_length=600)


@router.get("/since-visit")
def since_visit():
    return since_last_visit_summary()


@router.get("/visits")
def list_visits():
    return {"visits": [v.model_dump(mode="json") for v in get_list_store().list_visits()]}


@router.post("/visits")
def add_visit(body: VisitRequest):
    """Marks a visit with the person's own clinician and snapshots the list
    and the current findings, so the next summary shows only what is new."""
    when = body.date or date.today()
    if when > date.today():
        raise HTTPException(status_code=422, detail="A visit can't be in the future.")
    list_store = get_list_store()
    clinician = (body.clinician or "").strip() or list_store.get_profile().primary_clinician
    label = f"Visit with {clinician} on {when.isoformat()}" if clinician else f"Visit on {when.isoformat()}"
    baseline = list_store.create_baseline(label[:120])
    visit = list_store.add_visit(Visit(
        date=when.isoformat(), clinician=clinician, note=(body.note or "").strip() or None,
        baseline_id=baseline.id,
        finding_keys=[between_visits.finding_key(f) for f in _findings()],
    ))
    return {"visit": visit.model_dump(mode="json")}


@router.delete("/visits/{visit_id}")
def delete_visit(visit_id: str):
    if not get_list_store().delete_visit(visit_id):
        raise HTTPException(status_code=404, detail="No such visit.")
    return {"deleted": visit_id}


@router.get("/checkins")
def list_checkins():
    return {"checkins": [c.model_dump(mode="json") for c in get_list_store().list_checkins()]}


@router.post("/checkins")
def add_checkin(body: CheckinRequest):
    if not body.saw_someone and (body.kinds or body.where):
        raise HTTPException(status_code=422, detail="A 'no' answer has no details.")
    checkin = get_list_store().add_checkin(CareCheckin(
        saw_someone=body.saw_someone,
        kinds=list(dict.fromkeys(body.kinds)) if body.saw_someone else [],
        when=(body.when or "").strip() or None,
        where=(body.where or "").strip() or None,
        note=(body.note or "").strip() or None,
    ))
    return {"checkin": checkin.model_dump(mode="json")}


@router.post("/reset")
def reset_all():
    """Start over: builds the full-archive PDF from EVERYTHING stored, and
    only once those bytes exist wipes both stores. The PDF is the response,
    so the user cannot end up with cleared data and no archive - a failure
    anywhere before the wipe aborts with nothing deleted."""
    store = get_store()
    list_store = get_list_store()

    pdf_bytes = build_archive_pdf(
        records=store.list_all(),
        items=list_store.list_items(),
        baselines=list_store.list_baselines(),
        history=list_store.history(),
        findings=_findings(),
        labs=store.list_labs(),
        symptoms=list_store.list_symptoms(),
        profile=list_store.get_profile(),
    )

    store.clear_all()
    list_store.clear_all()

    filename = f"medconcierge_archive_{date.today().isoformat()}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.get("/export")
def export_records(format: str = "json"):
    store = get_store()
    records = store.list_all()

    if format == "json":
        list_store = get_list_store()
        return {
            "records": [r.model_dump(mode="json") for r in records],
            "med_list": [i.model_dump(mode="json") for i in list_store.list_items()],
            "baselines": [b.model_dump(mode="json") for b in list_store.list_baselines()],
            "history": [e.model_dump(mode="json") for e in list_store.history()],
            "symptoms": [x.model_dump(mode="json") for x in list_store.list_symptoms()],
            "profile": list_store.get_profile().model_dump(mode="json"),
            "visits": [v.model_dump(mode="json") for v in list_store.list_visits()],
            "care_checkins": [c.model_dump(mode="json") for c in list_store.list_checkins()],
        }

    if format == "pdf":
        list_store = get_list_store()
        screening = _screening_records()
        findings = _findings(screening)
        symptoms = list_store.list_symptoms()
        front = FrontSheetData(
            profile=list_store.get_profile(),
            items=list_store.list_items() or _records_as_items(screening),
            records=records,
            history=list_store.history(),
            findings=findings,
            symptoms=symptoms,
            open_questions=[o.text for o in list_store.list_observations()
                            if o.status == ObservationStatus.open],
            since=since_last_visit_summary(),
        )
        pdf_bytes = build_pdf(
            screening, findings=findings, labs=store.list_labs(),
            symptoms=symptoms, front=front,
        )
        filename = f"medication_summary_{date.today().isoformat()}.pdf"
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    if format == "card":
        list_store = get_list_store()
        pdf_bytes = build_card_pdf(
            list_store.get_profile(),
            list_store.list_items() or _records_as_items(_screening_records()),
        )
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=emergency_card.pdf"},
        )

    if format == "csv":
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "id",
                "kind",
                "name_as_written",
                "canonical_name",
                "rxcui",
                "dosage",
                "frequency",
                "overall_confidence",
                "needs_review",
                "source_filename",
                "created_at",
            ]
        )
        for r in records:
            writer.writerow(
                [
                    r.id,
                    r.kind.value,
                    r.extracted.name_as_written,
                    r.normalization.canonical_name or "",
                    r.normalization.rxcui or "",
                    r.extracted.dosage or "",
                    r.extracted.frequency or "",
                    r.overall_confidence,
                    r.needs_review,
                    r.source_filename or "",
                    r.created_at.isoformat(),
                ]
            )
        buffer.seek(0)
        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=medconcierge_export.csv"},
        )

    raise HTTPException(status_code=400, detail="format must be 'json', 'csv', or 'pdf'")
