"""Made-up residents for the clinician prototype (phase 3).

Every person, community and clinician here is fictional. Each resident is
built from the same pieces as a real household record (list items with
prescribers, a visit snapshot, check-ins, symptoms) and run through the real
interaction screen and between-visit summary, so what the panel shows is what
the real pipeline would produce. Nothing is written to disk: the demo lives
in memory, and "Reset demo" rebuilds it.
"""

from __future__ import annotations

import copy
import threading
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from app import between_visits as bv
from app.clinician import family, triage
from app.interactions.allergy import allergy_findings
from app.interactions.engine import evaluate
from app.schemas import (
    Allergy,
    Baseline,
    CareCheckin,
    Condition,
    HealthProfile,
    ItemStatus,
    ListHistoryEvent,
    MedListItem,
    OutsideCareKind,
    RecordKind,
    SymptomReport,
    Visit,
)
from app.storage.med_list import diff_against, item_to_record

CLINICIAN = "Dr. Elena Rivera"
COMMUNITIES = {
    "maple": {"name": "Maple Grove Assisted Living", "rounds_in_days": 3},
    "river": {"name": "Riverside Commons", "rounds_in_days": 10},
    "oak": {"name": "Oak Terrace Senior Living", "rounds_in_days": 17},
}

MED, SUP = RecordKind.medicine, RecordKind.supplement


@dataclass
class Resident:
    id: str
    community: str
    room: str
    representative: str
    profile: HealthProfile
    at_visit: list[MedListItem]
    items: list[MedListItem]
    history: list[ListHistoryEvent]
    visit: Visit | None
    checkins: list[CareCheckin]
    symptoms: list[SymptomReport]
    questions: list[str] = field(default_factory=list)
    actions: dict[str, str] = field(default_factory=dict)
    reviewed_by: str | None = None
    # What goes back to the family ("From your care team").
    ask_text: dict[str, str] = field(default_factory=dict)     # key -> question wording
    notes: dict[str, str] = field(default_factory=dict)        # key -> note on an accepted item
    answers: dict[str, dict] = field(default_factory=dict)     # key -> {"text", "at"}
    family_message: str = ""
    care_update: dict | None = None                             # last update sent at review


def findings_for(profile: HealthProfile, items: list[MedListItem]):
    recs = [item_to_record(i) for i in items if i.status == ItemStatus.active]
    return allergy_findings(profile, recs) + evaluate(recs)


# --- building one resident --------------------------------------------------------


class _Builder:
    def __init__(self, now: datetime):
        self.now = now

    def ago(self, days: float) -> datetime:
        return self.now - timedelta(days=days)

    def med(self, name, generic, dose=None, freq=None, who=CLINICIAN, days=420, kind=MED):
        t = self.ago(days)
        return MedListItem(id=str(uuid.uuid4()), kind=kind, name=name, canonical_name=name,
                           ingredient_name=generic, dosage=dose, frequency=freq,
                           prescriber=who, created_at=t, updated_at=t)

    def resident(self, *, name, dob, community, room, rep, base, visit_days, allergies=(),
                 no_known_allergies=False, conditions=(), other_info=None, changes=(),
                 checkins=(), symptoms=(), questions=()) -> Resident:
        profile = HealthProfile(
            full_name=name, date_of_birth=dob, allergies=[Allergy(**a) for a in allergies],
            no_known_allergies=no_known_allergies and not allergies,
            conditions=[Condition(name=c) for c in conditions],
            primary_clinician=CLINICIAN, pharmacy="Community pharmacy (demo)", other_info=other_info)
        items = [copy.deepcopy(i) for i in base]
        history = [ListHistoryEvent(item_id=i.id, action="created", detail="Added",
                                    item_snapshot=i, timestamp=i.created_at) for i in items]
        at_visit = [copy.deepcopy(i) for i in items]

        for op in changes:
            kind, when = op[0], self.ago(op[-1])
            if kind == "add":
                item = op[1]
                item.created_at = item.updated_at = when
                items.append(item)
                history.append(ListHistoryEvent(item_id=item.id, action="created",
                                                detail=f"Added ({item.prescriber})",
                                                item_snapshot=item, timestamp=when))
                continue
            target = next(i for i in items if i.ingredient_name == op[1])
            if kind == "stop":
                target.status = ItemStatus.stopped
                detail, action = "status: 'active' -> 'stopped'", "stopped"
            else:  # ("dose", generic, new_dose, days_ago)
                detail = f"dosage: '{target.dosage}' -> '{op[2]}'"
                target.dosage, action = op[2], "updated"
            target.updated_at = when
            history.append(ListHistoryEvent(item_id=target.id, action=action, detail=detail,
                                            item_snapshot=copy.deepcopy(target), timestamp=when))

        visit = None
        if visit_days is not None:
            vt = self.ago(visit_days)
            visit = Visit(date=vt.date().isoformat(), clinician=CLINICIAN, created_at=vt,
                          baseline_id="demo",
                          finding_keys=[bv.finding_key(f) for f in findings_for(profile, at_visit)])

        cks = []
        for days, saw, kinds, when_days, where, note in checkins:
            cks.append(CareCheckin(
                created_at=self.ago(days), saw_someone=saw,
                kinds=[OutsideCareKind(k) for k in kinds],
                when=self.ago(when_days).date().isoformat() if when_days is not None else None,
                where=where, note=note))
        cks.sort(key=lambda c: c.created_at, reverse=True)

        syms = [SymptomReport(name=sname, severity=sev, text=text or "", created_at=self.ago(d))
                for sname, points in symptoms for d, sev, text in points]

        return Resident(id=uuid.uuid4().hex[:10], community=community, room=room,
                        representative=rep, profile=profile, at_visit=at_visit, items=items,
                        history=history, visit=visit, checkins=cks, symptoms=syms,
                        questions=list(questions),
                        care_update=(family.build_update(
                            items={}, actions={}, notes={}, wording={}, answers={}, message="",
                            clinician=CLINICIAN, reviewed_on=visit.date) if visit else None))


def build_residents(now: datetime | None = None) -> list[Resident]:
    b = _Builder(now or datetime.utcnow())
    m = b.med
    R: list[Resident] = []

    # --- Maple Grove ------------------------------------------------------------
    R.append(b.resident(
        name="Dorothy Hale", dob="1938-04-12", community="maple", room="114",
        rep="Daughter: Carol Hale (health-care proxy)", visit_days=27,
        conditions=["Atrial fibrillation", "Osteoarthritis"], no_known_allergies=True,
        base=[m("Apixaban 5 mg", "apixaban", "5 mg", "twice daily"),
              m("Metoprolol succinate", "metoprolol", "50 mg", "once daily"),
              m("Acetaminophen", "acetaminophen", "500 mg", "as needed")],
        changes=[("add", m("Naproxen 500 mg", "naproxen", "500 mg", "twice daily",
                           who="Dr. Samuel Lin, City General ER"), 9)],
        checkins=[(8, True, ["er"], 10, "City General ER", "Fall in the bathroom, bruised hip; no fracture")],
        symptoms=[("Hip pain", [(34, 3, ""), (9, 7, "after the fall"), (2, 5, "")])],
    ))
    R.append(b.resident(
        name="Harold Brooks", dob="1941-09-30", community="maple", room="122",
        rep="Son: Michael Brooks (POA)", visit_days=31,
        conditions=["Type 2 diabetes", "COPD"], no_known_allergies=True,
        base=[m("Metformin 1000 mg", "metformin", "1000 mg", "twice daily"),
              m("Tiotropium inhaler", "tiotropium", "18 mcg", "once daily"),
              m("Calcium carbonate", "calcium", "600 mg", "twice daily", kind=SUP)],
        changes=[("add", m("Insulin glargine", "insulin glargine", "14 units", "at bedtime",
                           who="Dr. Priya Nair (hospitalist), St. Anne's Hospital"), 6),
                 ("add", m("Levofloxacin 750 mg", "levofloxacin", "750 mg", "once daily for 5 days",
                           who="Dr. Priya Nair (hospitalist), St. Anne's Hospital"), 6),
                 ("stop", "metformin", 6)],
        checkins=[(5, True, ["hospital"], 11, "St. Anne's Hospital", "Pneumonia, 5 days")],
    ))
    R.append(b.resident(
        name="Lillian Park", dob="1935-01-22", community="maple", room="105",
        rep="Niece: Grace Park", visit_days=29, conditions=["Hypertension", "Hypothyroidism"],
        allergies=[{"substance": "Sulfa drugs", "reaction": "rash"}],
        base=[m("Amlodipine", "amlodipine", "5 mg", "once daily"),
              m("Levothyroxine", "levothyroxine", "75 mcg", "every morning")],
        checkins=[(4, False, [], None, None, None)],
    ))
    R.append(b.resident(
        name="Raymond Ortiz", dob="1944-06-03", community="maple", room="131",
        rep="Wife: Teresa Ortiz", visit_days=24, conditions=["Parkinson's disease"],
        no_known_allergies=True,
        base=[m("Carbidopa/levodopa", "carbidopa", "25/100 mg", "three times daily")],
        checkins=[(3, False, [], None, None, None)],
        symptoms=[("Trouble sleeping", [(12, 3, "wakes around 3 a.m."), (3, 3, "")])],
    ))
    R.append(b.resident(
        name="Agnes Whitfield", dob="1930-11-17", community="maple", room="108",
        rep="Son: Robert Whitfield", visit_days=46, conditions=["Macular degeneration"],
        no_known_allergies=True, other_info="Legally blind; reads large print with a magnifier",
        base=[m("Vitamin D3", "vitamin d", "1000 IU", "once daily", kind=SUP)],
    ))
    R.append(b.resident(
        name="Eugene Fields", dob="1939-03-08", community="maple", room="117",
        rep="Daughter: Lisa Fields", visit_days=28, conditions=["Hypertension", "BPH"],
        no_known_allergies=True,
        base=[m("Lisinopril", "lisinopril", "10 mg", "once daily"),
              m("Tamsulosin", "tamsulosin", "0.4 mg", "at bedtime")],
        checkins=[(6, False, [], None, None, None)],
    ))

    # --- Riverside Commons -----------------------------------------------------
    R.append(b.resident(
        name="Evelyn Marsh", dob="1940-07-19", community="river", room="2B",
        rep="Daughter: Susan Marsh (POA)", visit_days=33, conditions=["Anxiety", "Depression", "Knee osteoarthritis"],
        no_known_allergies=True,
        base=[m("Lorazepam", "lorazepam", "0.5 mg", "at bedtime"),
              m("Sertraline", "sertraline", "50 mg", "once daily")],
        changes=[("add", m("Tramadol 50 mg", "tramadol", "50 mg", "every 6 hours as needed",
                           who="Dr. Mark Weber (orthopedics)"), 12)],
        checkins=[(11, True, ["other_doctor"], 13, "Dr. Mark Weber, orthopedics", "Knee pain; injection and tramadol")],
        symptoms=[("Drowsiness", [(10, 4, ""), (4, 6, "naps most of the afternoon")])],
    ))
    R.append(b.resident(
        name="Walter Greene", dob="1937-02-11", community="river", room="4A",
        rep="Son: James Greene", visit_days=26, conditions=["Hypertension", "Heart failure"],
        no_known_allergies=True,
        base=[m("Lisinopril", "lisinopril", "10 mg", "once daily"),
              m("Furosemide", "furosemide", "20 mg", "every morning")],
        changes=[("dose", "lisinopril", "20 mg", 18)],
        checkins=[(7, False, [], None, None, None)],
        symptoms=[("Dizziness", [(25, 3, ""), (15, 5, "when standing up"), (3, 8, "nearly fell twice")])],
    ))
    R.append(b.resident(
        name="Frances Doyle", dob="1942-12-01", community="river", room="1C",
        rep="Husband: Patrick Doyle", visit_days=22, conditions=["Hyperlipidemia"],
        no_known_allergies=True,
        base=[m("Atorvastatin", "atorvastatin", "20 mg", "at bedtime")],
        checkins=[(2, False, [], None, None, None)],
    ))
    R.append(b.resident(
        name="Arthur Bell", dob="1936-05-27", community="river", room="3D",
        rep="Daughter: Nancy Bell (POA)", visit_days=None,
        conditions=["Type 2 diabetes", "Chronic kidney disease stage 3"], no_known_allergies=True,
        other_info="Moved in 12 days ago; first visit not yet done",
        base=[m("Glipizide", "glipizide", "5 mg", "before breakfast", who="Dr. Tunde Okafor (previous PCP)", days=12),
              m("Losartan", "losartan", "50 mg", "once daily", who="Dr. Tunde Okafor (previous PCP)", days=12),
              m("Omeprazole", "omeprazole", "20 mg", "once daily", who="Dr. Tunde Okafor (previous PCP)", days=12)],
    ))
    R.append(b.resident(
        name="Mildred Shaw", dob="1943-08-14", community="river", room="2D",
        rep="Son: Daniel Shaw", visit_days=30, conditions=["Hypertension"], no_known_allergies=True,
        base=[m("Hydrochlorothiazide", "hydrochlorothiazide", "12.5 mg", "once daily")],
        changes=[("add", m("Fish oil", "fish oil", "1000 mg", "once daily", who="Family (over the counter)", kind=SUP), 14)],
        checkins=[(5, False, [], None, None, None)],
    ))
    R.append(b.resident(
        name="Clarence Hunt", dob="1934-10-05", community="river", room="5A",
        rep="Granddaughter: Amy Hunt", visit_days=25, conditions=["Glaucoma"], no_known_allergies=True,
        base=[m("Latanoprost eye drops", "latanoprost", "1 drop each eye", "at bedtime")],
        checkins=[(1, False, [], None, None, None)],
    ))

    # --- Oak Terrace -------------------------------------------------------------
    R.append(b.resident(
        name="Margaret Quinn", dob="1939-02-28", community="oak", room="12",
        rep="Daughter: Ellen Quinn", visit_days=32, conditions=["COPD"],
        allergies=[{"substance": "Penicillin", "reaction": "hives, throat swelling", "severity": "severe"}],
        base=[m("Albuterol inhaler", "albuterol", "2 puffs", "as needed")],
        changes=[("add", m("Amoxicillin 500 mg", "amoxicillin", "500 mg", "three times daily",
                           who="QuickCare Urgent Care"), 2)],
        checkins=[(1, True, ["urgent_care"], 2, "QuickCare Urgent Care", "Sinus infection")],
    ))
    R.append(b.resident(
        name="Frank Delgado", dob="1945-04-09", community="oak", room="7",
        rep="Wife: Rosa Delgado", visit_days=27, conditions=["Iron-deficiency anemia"],
        no_known_allergies=True,
        base=[m("Ferrous sulfate (iron)", "iron", "325 mg", "once daily", kind=SUP)],
        changes=[("add", m("Doxycycline 100 mg", "doxycycline", "100 mg", "twice daily for 7 days",
                           who="QuickCare Urgent Care"), 5)],
        checkins=[(4, True, ["urgent_care"], 5, "QuickCare Urgent Care", "Cellulitis on the leg")],
    ))
    R.append(b.resident(
        name="Ruth Ellison", dob="1937-07-07", community="oak", room="3",
        rep="Son: Peter Ellison", visit_days=21, conditions=["Eczema", "Hypertension"],
        no_known_allergies=True,
        base=[m("Losartan", "losartan", "25 mg", "once daily")],
        changes=[("add", m("Triamcinolone 0.1% cream", "triamcinolone", "thin layer", "twice daily",
                           who="Dr. Joan Patel (dermatology)"), 8)],
        checkins=[(7, True, ["other_doctor"], 9, "Dr. Joan Patel, dermatology", "Rash on both arms")],
    ))
    R.append(b.resident(
        name="George Albright", dob="1933-12-19", community="oak", room="15",
        rep="Daughter: Karen Albright (POA)", visit_days=29, conditions=["Heart failure"],
        no_known_allergies=True,
        base=[m("Furosemide", "furosemide", "40 mg", "every morning"),
              m("Carvedilol", "carvedilol", "6.25 mg", "twice daily")],
        checkins=[(3, False, [], None, None, None)],
        questions=["Can the water pill be lowered now that his ankles aren't swollen?"],
    ))
    R.append(b.resident(
        name="Helen Novak", dob="1941-03-25", community="oak", room="9",
        rep="Son: Mark Novak", visit_days=28, conditions=["Hypothyroidism", "Depression"],
        no_known_allergies=True,
        base=[m("Levothyroxine", "levothyroxine", "50 mcg", "every morning"),
              m("Escitalopram", "escitalopram", "10 mg", "once daily")],
        checkins=[(6, False, [], None, None, None)],
        symptoms=[("Fatigue", [(40, 5, ""), (6, 6, "more tired in the afternoons")])],
    ))
    R.append(b.resident(
        name="Stanley Kim", dob="1946-09-02", community="oak", room="11",
        rep="Wife: June Kim", visit_days=23, conditions=["Hyperlipidemia", "Gout"],
        no_known_allergies=True,
        base=[m("Rosuvastatin", "rosuvastatin", "10 mg", "once daily"),
              m("Allopurinol", "allopurinol", "100 mg", "once daily")],
        checkins=[(2, False, [], None, None, None)],
    ))

    # A conversation already under way, so the family side has something in it:
    # the clinician asked Helen's son about her tiredness, and he answered.
    helen = next(r for r in R if r.profile.full_name == "Helen Novak")
    helen.actions["sym:fatigue"] = "ask"
    helen.answers["sym:fatigue"] = {
        "text": "Worst after lunch. She has been skipping her afternoon walk and napping instead.",
        "at": b.ago(1).isoformat()}
    stanley = next(r for r in R if r.profile.full_name == "Stanley Kim")
    stanley.care_update["message"] = "No changes this month. Keep the allopurinol with breakfast."
    return R


# --- the panel ------------------------------------------------------------------------


def _age(dob: str, today: date) -> int | None:
    try:
        d = date.fromisoformat(dob)
    except (TypeError, ValueError):
        return None
    return today.year - d.year - ((today.month, today.day) < (d.month, d.day))


class DemoPanel:
    """In-memory demo state. One instance per server process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.built_at = datetime.utcnow()
            self.residents = {r.id: r for r in build_residents(self.built_at)}

    # --- derived views ---

    def _summary(self, r: Resident, now: datetime) -> dict:
        diff = None
        if r.visit is not None:
            diff = diff_against(Baseline(id="demo", name="visit", created_at=r.visit.created_at,
                                         items=r.at_visit), r.items)
        return bv.build_summary(
            profile=r.profile, items=r.items, records=[], history=r.history,
            visits=[r.visit] if r.visit else [], baseline_diff=diff, checkins=r.checkins,
            findings=findings_for(r.profile, r.items), symptoms=r.symptoms, now=now)

    def _row(self, r: Resident, now: datetime) -> dict:
        s = self._summary(r, now)
        reasons = triage.reasons_for(s, r.actions, r.questions)
        tier = triage.tier_of(reasons)
        new_f = [f for f in s["new_findings"]
                 if r.actions.get(f"finding:{f['title']}|{'+'.join(f['involved'])}") not in ("accepted", "dismissed")]
        last = r.visit.created_at if r.visit else None
        comm = COMMUNITIES[r.community]
        return {
            "id": r.id, "name": r.profile.full_name, "age": _age(r.profile.date_of_birth, now.date()),
            "community": r.community, "community_name": comm["name"], "room": r.room,
            "tier": tier, "tier_label": triage.TIER_LABELS[tier],
            "reasons": reasons, "chips": s["chips"] if tier != "stable" else [],
            "new_interactions": len(new_f),
            "worst_new": ("major" if any(f["severity"] == "major" for f in new_f) else
                          "moderate" if any(f["severity"] == "moderate" for f in new_f) else
                          "info" if new_f else None),
            "outside_care": bool(s["outside_care"]),
            "last_reviewed": r.visit.date if r.visit else None,
            "days_since_review": (now - last).days if last else None,
            "never_reviewed": r.visit is None,
            "next_visit": (now.date() + timedelta(days=comm["rounds_in_days"])).isoformat(),
        }

    def panel(self) -> dict:
        now = datetime.utcnow()
        with self._lock:
            rows = [self._row(r, now) for r in self.residents.values()]
        rank = {t: n for n, t in enumerate(triage.TIERS)}
        rows.sort(key=lambda x: (rank[x["tier"]], -(x["days_since_review"] or 999)))
        return {
            "clinician": CLINICIAN,
            "communities": [{"id": k, "name": v["name"],
                             "next_rounds": (now.date() + timedelta(days=v["rounds_in_days"])).isoformat()}
                            for k, v in COMMUNITIES.items()],
            "tiers": [{"id": t, "label": triage.TIER_LABELS[t]} for t in triage.TIERS],
            "patients": rows,
        }

    def patient(self, rid: str) -> dict:
        now = datetime.utcnow()
        with self._lock:
            r = self.residents.get(rid)
            if r is None:
                raise KeyError(rid)
            s = self._summary(r, now)
            row = self._row(r, now)
            keys = triage.item_keys(s)
            findings = findings_for(r.profile, r.items)
            known = set(r.visit.finding_keys) if r.visit else set()
            usual = bv.usual_prescriber(r.profile, r.items, {})
            meds = []
            for i in sorted(r.items, key=lambda i: (i.status != ItemStatus.active, i.kind != MED, i.name.lower())):
                meds.append({
                    "id": i.id, "name": i.name, "kind": i.kind.value, "dosage": i.dosage,
                    "frequency": i.frequency, "status": i.status.value, "who": i.prescriber,
                    "outside": bv.outside_reason(i, {}, r.profile, usual),
                    "high_risk": triage.is_high_risk(i.name),
                })
            series: dict[str, list] = {}
            for sym in sorted(r.symptoms, key=lambda x: x.created_at):
                series.setdefault(sym.label, []).append(
                    {"at": sym.created_at.isoformat(), "severity": sym.severity, "text": sym.text})
            agenda = [{"key": k, "text": next((x["text"] for x in row["reasons"] if x["key"] == k), k),
                       "answer": (r.answers.get(k) or {}).get("text")}
                      for k, a in r.actions.items() if a == "ask"]
            agenda += [{"key": None, "text": q} for q in r.questions]
            last_ck = r.checkins[0] if r.checkins else None
            return {
                **row,
                "dob": r.profile.date_of_birth,
                "representative": r.representative,
                "profile": r.profile.model_dump(mode="json"),
                "allergy_status": r.profile.allergy_status,
                "since": s,
                "since_actions": {k: r.actions.get(k) for k in keys},
                "meds": meds,
                "findings": [{"title": f.title, "severity": f.severity.value, "category": f.category.value,
                              "involved": f.involved, "explanation": f.explanation,
                              "new": bv.finding_key(f) not in known if r.visit else None}
                             for f in findings],
                "symptom_series": series,
                "agenda": agenda,
                "last_checkin": ({"at": last_ck.created_at.isoformat(), "saw_someone": last_ck.saw_someone,
                                  "label": last_ck.label if last_ck.saw_someone else None}
                                 if last_ck else None),
                "reviewed_by": r.reviewed_by,
                "family": self._family_draft(r, s),
            }

    # --- the family side ---

    def _family_draft(self, r: Resident, s: dict) -> dict:
        items = triage.item_keys(s)
        return {
            "questions": family.open_questions(items, r.actions, r.ask_text, r.answers),
            "notes": {k: r.notes.get(k, "") for k, a in r.actions.items() if a == "accepted" and k in items},
            "message": r.family_message,
            "would_send": family.build_update(
                items=items, actions=r.actions, notes=r.notes, wording=r.ask_text, answers=r.answers,
                message=r.family_message, clinician=CLINICIAN, reviewed_on=date.today().isoformat()),
            "last_update": r.care_update,
        }

    def family_view(self, rid: str) -> dict:
        """Exactly what the family's app would show: no tiers, no findings."""
        now = datetime.utcnow()
        with self._lock:
            r = self._get(rid)
            items = triage.item_keys(self._summary(r, now))
            comm = COMMUNITIES[r.community]
            return {
                "patient": r.profile.full_name,
                "representative": r.representative,
                "clinician": CLINICIAN,
                "next_visit": (now.date() + timedelta(days=comm["rounds_in_days"])).isoformat(),
                "update": r.care_update,
                "questions": [{k: q[k] for k in ("key", "text", "answer")}
                              for q in family.open_questions(items, r.actions, r.ask_text, r.answers)],
            }

    def _get(self, rid: str) -> Resident:
        r = self.residents.get(rid)
        if r is None:
            raise KeyError(rid)
        return r

    def _check_key(self, r: Resident, key: str, want: str) -> None:
        items = triage.item_keys(self._summary(r, datetime.utcnow()))
        if key not in items or r.actions.get(key) != want:
            raise ValueError(key)

    def set_family_text(self, rid: str, key: str, kind: str, text: str) -> None:
        """kind 'question' rewords an Ask-patient item; 'note' is the family
        note on an accepted one. Empty text goes back to the default / no note."""
        with self._lock:
            r = self._get(rid)
            self._check_key(r, key, "ask" if kind == "question" else "accepted")
            store = r.ask_text if kind == "question" else r.notes
            if text.strip():
                store[key] = text.strip()
            else:
                store.pop(key, None)

    def set_family_message(self, rid: str, text: str) -> None:
        with self._lock:
            self._get(rid).family_message = text.strip()

    def answer(self, rid: str, key: str, text: str) -> None:
        """The family answering a question (in the demo, from the family preview)."""
        with self._lock:
            r = self._get(rid)
            self._check_key(r, key, "ask")
            if text.strip():
                r.answers[key] = {"text": text.strip(), "at": datetime.utcnow().isoformat()}
            else:
                r.answers.pop(key, None)

    # --- clinician actions ---

    def set_action(self, rid: str, key: str, action: str | None) -> None:
        with self._lock:
            r = self.residents.get(rid)
            if r is None:
                raise KeyError(rid)
            now = datetime.utcnow()
            if key not in triage.item_keys(self._summary(r, now)):
                raise ValueError(key)
            if action:
                r.actions[key] = action
            else:
                r.actions.pop(key, None)

    def mark_reviewed(self, rid: str, by: str = CLINICIAN) -> None:
        """The new snapshot: everything now on the record counts as seen."""
        with self._lock:
            r = self.residents.get(rid)
            if r is None:
                raise KeyError(rid)
            now = datetime.utcnow()
            items = triage.item_keys(self._summary(r, now))
            r.care_update = family.build_update(
                items=items, actions=r.actions, notes=r.notes, wording=r.ask_text, answers=r.answers,
                message=r.family_message, clinician=by, reviewed_on=date.today().isoformat())
            r.ask_text.clear()
            r.notes.clear()
            r.answers.clear()
            r.family_message = ""
            r.at_visit = [copy.deepcopy(i) for i in r.items]
            r.visit = Visit(date=date.today().isoformat(), clinician=by, created_at=now,
                            baseline_id="demo",
                            finding_keys=[bv.finding_key(f) for f in findings_for(r.profile, r.items)])
            r.actions.clear()
            r.questions.clear()
            r.reviewed_by = by


_panel: DemoPanel | None = None
_panel_lock = threading.Lock()


def get_panel() -> DemoPanel:
    global _panel
    with _panel_lock:
        if _panel is None:
            _panel = DemoPanel()
        return _panel
