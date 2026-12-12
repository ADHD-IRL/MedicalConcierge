"""What happened between visits with the person's own clinician.

A clinician who sees someone monthly needs the month in one glance: care
from anyone else (ER, urgent care, another doctor), medicines that came from
outside the practice, interactions that are new since the last visit, and
symptoms that moved. This module builds that summary for the household app
today; the clinician panel will later read the same structure.

The comparison point is a Visit: marking one snapshots the list (a baseline)
and the set of findings, so "new" means "not there when you last saw them".
With no visit marked yet, the last 30 days stand in for it.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from app.schemas import (
    CareCheckin,
    Finding,
    FindingSeverity,
    HealthProfile,
    ItemStatus,
    MedListItem,
    NormalizedRecord,
    OutsideCareKind,
    SymptomReport,
    Visit,
)

FALLBACK_DAYS = 30
CHECKIN_EVERY_DAYS = 30
CHECKIN_QUIET_AFTER_VISIT_DAYS = 7

_PHARMACY = re.compile(
    r"pharmac|\bcvs\b|walgreens|rite ?aid|walmart|costco|kroger|publix|health mart|"
    r"express scripts|optum ?rx|mail.?order|drugstore", re.I)
_HOSPITAL = re.compile(r"emergency|urgent care|discharg|hospital|admitted|admission", re.I)
_HOSPITAL_ABBR = re.compile(r"\b(?:ER|ED|E\.R\.|E\.D\.)\b")  # case-sensitive: "Ed" is a name
_GENERIC = {
    "dr", "md", "do", "np", "pa", "fnp", "aprn", "rn", "phd", "dnp", "mbbs", "doctor", "the",
    "and", "of", "clinic", "medical", "center", "centre", "health", "healthcare", "group",
    "practice", "associates", "office", "physicians", "care", "primary", "jr", "sr", "iii",
    # placeholders documents use when no name is given
    "provider", "providers", "prescriber", "physician", "pcp", "unknown", "per", "nurse",
    "practitioner", "self", "patient", "otc", "none", "not", "listed", "see", "label",
    # bought over the counter, by the person or their family: no prescriber
    "family", "over", "counter", "son", "daughter", "wife", "husband", "caregiver",
}


# --- who prescribed it ---------------------------------------------------------


def _surname(name: str) -> str | None:
    """'Smith, John MD', 'Dr. John Smith' and 'John Smith, MD' all give 'smith'."""
    head = name.split(",")[0] if "," in name else name
    words = [w for w in re.findall(r"[a-z]+", head.lower()) if w not in _GENERIC and len(w) > 1]
    if not words and "," in name:  # 'Dr, Smith'-style oddities: fall back to the whole string
        words = [w for w in re.findall(r"[a-z]+", name.lower()) if w not in _GENERIC and len(w) > 1]
    return words[-1] if words else None


def same_clinician(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    sa, sb = _surname(a), _surname(b)
    return bool(sa and sb and sa == sb)


def prescriber_of(item: MedListItem, by_id: dict[str, NormalizedRecord]) -> str | None:
    if item.prescriber:
        return item.prescriber
    r = by_id.get(item.source_record_id or "")
    return r.extracted.prescriber_or_source if r is not None else None


def _is_pharmacy(who: str, profile: HealthProfile) -> bool:
    return bool(_PHARMACY.search(who)) or (
        bool(profile.pharmacy) and who.strip().lower() == profile.pharmacy.strip().lower())


def usual_prescriber(profile: HealthProfile, items: list[MedListItem],
                     by_id: dict[str, NormalizedRecord]) -> str | None:
    """The person's own clinician: the one they named, else whoever wrote
    most of the active list (if that is a clear majority)."""
    if profile.primary_clinician:
        return profile.primary_clinician
    names = [w for w in (prescriber_of(i, by_id) for i in items if i.status == ItemStatus.active)
             if w and not _is_pharmacy(w, profile)]
    if not names:
        return None
    counts: dict[str, list[str]] = {}
    for n in names:
        counts.setdefault(_surname(n) or n.lower(), []).append(n)
    best = max(counts.values(), key=len)
    return best[0] if len(best) >= 2 and len(best) * 2 >= len(names) else None


def outside_reason(item: MedListItem, by_id: dict[str, NormalizedRecord],
                   profile: HealthProfile, usual: str | None) -> str | None:
    """Why this item looks like it came from outside the practice, or None."""
    who = prescriber_of(item, by_id)
    r = by_id.get(item.source_record_id or "")
    # "ER"/"ED" are only read from who wrote it and the file name: on a
    # medicine line "ER" means extended-release (Bupropion ER), not the ER.
    source = " ".join(x for x in (who, r.source_filename if r else None) if x)
    text = " ".join(x for x in (source, r.extracted.raw_text if r else None) if x)
    if _HOSPITAL.search(text) or _HOSPITAL_ABBR.search(source):
        return "from a hospital, ER or urgent-care document"
    if not who or _is_pharmacy(who, profile):
        return None
    if usual and _surname(who) and not same_clinician(who, usual):
        return f"prescribed by {who}"
    return None


# --- findings -------------------------------------------------------------------


def finding_key(f: Finding) -> str:
    return f.rule_id + "|" + ",".join(sorted(f.involved_record_ids))


# --- the summary ------------------------------------------------------------------


def _item_name(i: MedListItem) -> str:
    return i.canonical_name or i.name


def _med(i: MedListItem, change: str, by_id, profile, usual, detail: str = "") -> dict:
    return {
        "id": i.id, "name": _item_name(i), "kind": i.kind.value, "dosage": i.dosage,
        "frequency": i.frequency, "change": change, "detail": detail,
        "who": prescriber_of(i, by_id),
        "outside": outside_reason(i, by_id, profile, usual),
    }


def _short_date(d: date | datetime) -> str:
    return f"{d.month}/{d.day}"


def checkin_due(checkins: list[CareCheckin], visit: Visit | None, has_data: bool,
                now: datetime) -> bool:
    if not has_data:
        return False
    if checkins and checkins[0].created_at > now - timedelta(days=CHECKIN_EVERY_DAYS):
        return False
    if visit and visit.created_at > now - timedelta(days=CHECKIN_QUIET_AFTER_VISIT_DAYS):
        return False
    return True


def build_summary(*, profile: HealthProfile, items: list[MedListItem], records: list[NormalizedRecord],
                  history, visits: list[Visit], baseline_diff, checkins: list[CareCheckin],
                  findings: list[Finding], symptoms: list[SymptomReport],
                  now: datetime | None = None) -> dict:
    """Everything that changed since the reference point, plus the short
    'chips' a busy reader scans first. `baseline_diff` is the store's diff
    against the last visit's snapshot, or None."""
    now = now or datetime.utcnow()
    visit = visits[0] if visits else None
    cutoff = visit.created_at if visit else now - timedelta(days=FALLBACK_DAYS)
    by_id = {r.id: r for r in records}
    usual = usual_prescriber(profile, items, by_id)

    # Medicines: net change against the snapshot when there is one.
    meds: list[dict] = []
    if baseline_diff is not None:
        meds += [_med(i, "added", by_id, profile, usual) for i in baseline_diff.added]
        meds += [_med(i, "stopped", by_id, profile, usual) for i in baseline_diff.stopped]
        for c in baseline_diff.changed:
            detail = "; ".join(f"{ch.field} {ch.before or '-'} -> {ch.after or '-'}" for ch in c.changes)
            meds.append(_med(c.item, "changed", by_id, profile, usual, detail))
    else:
        current = {i.id: i for i in items}
        seen: set[str] = set()
        for e in sorted(history, key=lambda e: e.timestamp, reverse=True):
            i = current.get(e.item_id)
            if i is None or e.timestamp < cutoff or e.item_id in seen:
                continue
            if e.action == "created" and i.status == ItemStatus.active:
                meds.append(_med(i, "added", by_id, profile, usual))
            elif e.action == "stopped" and i.status == ItemStatus.stopped and i.created_at < cutoff:
                meds.append(_med(i, "stopped", by_id, profile, usual))
            elif e.action == "updated" and i.status == ItemStatus.active and i.created_at < cutoff:
                meds.append(_med(i, "changed", by_id, profile, usual, e.detail))
            else:
                continue
            seen.add(e.item_id)
    order = {"added": 0, "changed": 1, "stopped": 2}
    meds.sort(key=lambda m: (order[m["change"]], m["outside"] is None, m["name"].lower()))

    outside_ids = {i.id for i in items if i.status == ItemStatus.active
                   and outside_reason(i, by_id, profile, usual)}
    changed_ids = {m["id"] for m in meds if m["change"] != "stopped"}

    # Findings that were not there at the last visit (or, with no visit,
    # that involve something that changed recently).
    if visit:
        known = set(visit.finding_keys)
        new_findings = [f for f in findings if finding_key(f) not in known]
    else:
        new_findings = [f for f in findings if changed_ids & set(f.involved_record_ids)]
    new_f = [{
        "title": f.title, "severity": f.severity.value, "category": f.category.value,
        "involved": f.involved,
        "involves_outside": bool(outside_ids & set(f.involved_record_ids)),
    } for f in new_findings]

    # Symptoms that were reported since, with where they started from.
    series: dict[str, list[SymptomReport]] = {}
    for s in sorted(symptoms, key=lambda s: s.created_at):
        series.setdefault(s.label.lower(), []).append(s)
    sym = []
    for entries in series.values():
        after = [e for e in entries if e.created_at >= cutoff]
        if not after:
            continue
        before = [e for e in entries if e.created_at < cutoff and e.severity is not None]
        rated = [e for e in after if e.severity is not None]
        start = before[-1].severity if before else (rated[0].severity if rated else None)
        latest = rated[-1].severity if rated else None
        sym.append({"name": after[-1].label, "from": start, "to": latest, "reports": len(after),
                    "new": not [e for e in entries if e.created_at < cutoff],
                    "last_at": after[-1].created_at.isoformat()})
    sym.sort(key=lambda x: ((x["to"] or 0) - (x["from"] or 0), x["to"] or 0), reverse=True)

    care = [c for c in checkins if c.saw_someone and c.created_at >= cutoff]
    care_out = [{"id": c.id, "label": c.label, "kinds": [k.value for k in c.kinds],
                 "when": c.when, "where": c.where, "note": c.note,
                 "recorded": c.created_at.isoformat()} for c in care]
    last_check = checkins[0] if checkins else None

    chips = _chips(care, meds, new_f, sym)
    return {
        "visit": visit.model_dump(mode="json") if visit else None,
        "since": cutoff.isoformat(),
        "days": max(0, (now - cutoff).days),
        "fallback_days": None if visit else FALLBACK_DAYS,
        "usual_prescriber": usual,
        "outside_care": care_out,
        "meds": meds,
        "new_findings": new_f,
        "symptoms": sym,
        "chips": chips,
        "checkin": {
            "due": checkin_due(checkins, visit, bool(items or records), now),
            "last_at": last_check.created_at.isoformat() if last_check else None,
            "last_saw_someone": last_check.saw_someone if last_check else None,
            "ask_since": visit.date if visit else (
                last_check.created_at.date().isoformat() if last_check else None),
        },
    }


def _chips(care: list[CareCheckin], meds: list[dict], findings: list[dict], sym: list[dict]) -> list[dict]:
    """Short labels in triage order: urgent, this week, at the visit."""
    out: list[dict] = []
    for c in care:
        acute = {OutsideCareKind.er, OutsideCareKind.hospital} & set(c.kinds)
        when = c.when or _short_date(c.created_at)
        if len(when) == 10 and when[4] == "-":
            when = f"{int(when[5:7])}/{int(when[8:])}"
        label = ("Hospital stay" if OutsideCareKind.hospital in c.kinds else "ER visit") if acute else (
            "Urgent care" if OutsideCareKind.urgent_care in c.kinds else "Other doctor")
        out.append({"text": f"{label} {when}", "level": "urgent" if acute else "week"})
    for f in findings:
        if f["severity"] == FindingSeverity.major.value:
            out.append({"text": "New important interaction", "level": "urgent"})
        elif f["severity"] == FindingSeverity.moderate.value:
            out.append({"text": "New interaction to ask about", "level": "week"})
    outside_new = [m for m in meds if m["outside"] and m["change"] in ("added", "changed")]
    whos = sorted({m["who"] for m in outside_new if m["who"]})
    if whos:
        out.append({"text": "New prescriber: " + ", ".join(whos[:2]), "level": "week"})
    elif outside_new:
        out.append({"text": "Medicine from outside the practice", "level": "week"})
    for kind, sign in (("added", "+"), ("stopped", "-")):
        n = sum(1 for m in meds if m["change"] == kind)
        if n:
            out.append({"text": f"{sign}{n} {'med' if n == 1 else 'meds'}", "level": "visit"})
    n = sum(1 for m in meds if m["change"] == "changed")
    if n:
        out.append({"text": f"{n} dose change{'s' if n > 1 else ''}", "level": "visit"})
    for s in sym:
        a, b = s["from"], s["to"]
        if b is None:
            continue
        if a is not None and a != b:
            text = f"{s['name']} {a}→{b}"
        elif s["new"]:
            text = f"New: {s['name']} {b}/10"
        else:
            continue
        rise = (b - a) if a is not None else 0
        level = "urgent" if b >= 8 or rise >= 3 else "week" if rise > 0 or (s["new"] and b >= 5) else "visit"
        out.append({"text": text, "level": level})
    rank = {"urgent": 0, "week": 1, "visit": 2}
    seen: set[str] = set()
    uniq = []
    for c in sorted(out, key=lambda c: rank[c["level"]]):
        if c["text"] not in seen:
            seen.add(c["text"])
            uniq.append(c)
    return uniq
