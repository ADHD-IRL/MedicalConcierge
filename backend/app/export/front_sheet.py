"""The clinician front sheet and the emergency wallet card.

The front sheet is page one of the doctor PDF: the things a clinician reads in
the first 30 seconds of a visit - who, allergies, conditions, what they take
now, what changed recently, what they've noticed, and what they want to ask.
Everything after it is supporting detail.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import fitz

from app.schemas import (
    Finding,
    FindingSeverity,
    HealthProfile,
    ItemStatus,
    ListHistoryEvent,
    MedListItem,
    NormalizedRecord,
    RecordKind,
    SymptomReport,
)

_STOPPED_TEXT = re.compile(r"\bD\s*/\s*C\b|discontinu|\bstopped\b|no longer tak", re.I)

_BLACK = (0.0, 0.0, 0.0)
_GRAY = (0.38, 0.38, 0.38)
_RED = (0.72, 0.11, 0.11)
_AMBER = (0.62, 0.42, 0.03)
_RULE = (0.80, 0.82, 0.85)
_SHADE = (0.95, 0.96, 0.97)
_RED_SHADE = (0.99, 0.93, 0.93)


@dataclass
class FrontSheetData:
    profile: HealthProfile
    items: list[MedListItem]
    records: list[NormalizedRecord]
    history: list[ListHistoryEvent]
    findings: list[Finding]
    symptoms: list[SymptomReport]
    open_questions: list[str] = field(default_factory=list)
    changes_window_days: int = 90
    since: dict | None = None  # between_visits.build_summary(...)


# --- matching helpers ---------------------------------------------------------


def _record_mentions_item(r: NormalizedRecord, i: MedListItem) -> bool:
    rec = " | ".join(x for x in (r.extracted.name_as_written, r.normalization.canonical_name,
                                 r.normalization.ingredient_name) if x).lower()
    keys = [k.lower() for k in (i.ingredient_name, re.sub(r"\(.*?\)", "", i.name).strip())
            if k and len(k) > 3]
    if any(k in rec for k in keys):
        return True
    ing = (r.normalization.ingredient_name or "").lower()
    return len(ing) > 3 and ing in (i.canonical_name or i.name).lower()


def documents_say_stopped(item: MedListItem, records: list[NormalizedRecord]) -> bool:
    """Same rule the Today screen uses: a source document marks it stopped
    while the list still has it active."""
    if item.status != ItemStatus.active:
        return False
    return any(
        _STOPPED_TEXT.search(" ".join(r.extracted.ambiguities) + " " + (r.extracted.raw_text or ""))
        and _record_mentions_item(r, item)
        for r in records
    )


def _prescriber(item: MedListItem, by_id: dict[str, NormalizedRecord]) -> str | None:
    if item.prescriber:
        return item.prescriber
    r = by_id.get(item.source_record_id or "")
    return r.extracted.prescriber_or_source if r is not None else None


def _source_of(item: MedListItem, by_id: dict[str, NormalizedRecord], usual: str | None) -> str:
    r = by_id.get(item.source_record_id or "")
    who = _prescriber(item, by_id)
    if r is None:
        return who if who and who != usual else "patient"
    bits = [b for b in (None if who == usual else who, r.extracted.date_documented) if b]
    return ", ".join(bits) or "document"


def _short_name(item: MedListItem) -> str:
    """The name as written is usually what both patient and clinician say;
    RxNorm's canonical string is precise but often three lines long."""
    name = (item.name or "").strip()
    canon = (item.canonical_name or "").strip()
    if not name:
        return canon
    if canon and len(canon) <= 34 and canon.lower() != name.lower():
        return canon
    return name


def symptom_summary(symptoms: list[SymptomReport]) -> list[str]:
    """One line per symptom series, most recently reported first: the
    severity trend a clinician wants ('Fatigue 4 -> 7 over 5 check-ins')."""
    series: dict[str, list[SymptomReport]] = {}
    for s in sorted(symptoms, key=lambda s: s.created_at):
        series.setdefault(s.label.lower(), []).append(s)
    lines = []
    for entries in sorted(series.values(), key=lambda e: e[-1].created_at, reverse=True):
        last = entries[-1]
        rated = [e for e in entries if e.severity is not None]
        line = (last.name or "").strip() or None
        bits = [line] if line else []
        if rated:
            first, latest = rated[0].severity, rated[-1].severity
            bits.append(f"{latest}/10" if len(rated) == 1 or first == latest
                        else f"{first} -> {latest}/10 ({'worse' if latest > first else 'better'})")
        span = (f"{entries[0].created_at:%Y-%m-%d}" if len(entries) == 1 else
                f"{entries[0].created_at:%Y-%m-%d} to {last.created_at:%Y-%m-%d}, {len(entries)} reports")
        if last.onset:
            span += f"; started {last.onset}"
        detail = next((e.text for e in reversed(entries) if e.text), "")
        head = " ".join(bits)
        text = f"{head}  ({span})" if head else f"({span})"
        if detail:
            text += f'  "{detail}"'
        lines.append(text)
    return lines


# --- layout primitives (operate on the shared _Writer) --------------------------


def _section(w, title: str, color=_BLACK) -> None:
    w.space(2)
    w.text(title, size=10, bold=True, color=color, gap=1)


def _wrap(text: str, font: str, size: float, width: float) -> list[str]:
    out, cur = [], ""
    for word in (text or "").split():
        trial = f"{cur} {word}".strip()
        if not cur or fitz.get_text_length(trial, fontname=font, fontsize=size) <= width:
            cur = trial
        else:
            out.append(cur)
            cur = word
    if cur:
        out.append(cur)
    return out or [""]


def _table(w, left: float, width: float, cols: list[tuple[str, float]],
           rows: list[tuple[list[str], tuple | None]], size: float = 7.8) -> None:
    """cols: (header, fraction of width). rows: (cells, row colour or None)."""
    widths = [width * f for _, f in cols]
    pad = 1.8
    line_h = size * 1.22

    def draw_row(cells, bold=False, fill=None, color=_BLACK):
        font = "hebo" if bold else "helv"
        wrapped = [_wrap(c, font, size, wd - 2 * pad) for c, wd in zip(cells, widths)]
        h = max(len(x) for x in wrapped) * line_h + 2 * pad
        w._ensure(h)
        if fill:
            w.page.draw_rect(fitz.Rect(left, w.y, left + width, w.y + h), color=None, fill=fill)
        x = left
        for lines, wd in zip(wrapped, widths):
            for k, ln in enumerate(lines):
                w.page.insert_text((x + pad, w.y + pad + size + k * line_h), ln,
                                   fontname=font, fontsize=size, color=color)
            x += wd
        w.y += h
        w.page.draw_line((left, w.y), (left + width, w.y), color=_RULE, width=0.5)

    draw_row([h for h, _ in cols], bold=True, fill=_SHADE)
    for cells, tone in rows:
        draw_row(cells, fill=_RED_SHADE if tone == _RED else None,
                 color=_RED if tone == _RED else _BLACK)
    w.space(4)


# --- the front sheet ----------------------------------------------------------


def render_front_sheet(w, d: FrontSheetData, margin: float, text_w: float) -> None:
    p = d.profile
    w.text("Patient summary for the clinician", size=15, bold=True, gap=1)
    who = []
    if p.full_name:
        who.append(p.full_name)
    if p.date_of_birth:
        who.append(f"DOB {p.date_of_birth}")
    who.append(f"Prepared {date.today().isoformat()} by the patient using Conductor")
    w.text("  -  ".join(who), size=9.5, color=_GRAY, gap=1)
    care = [x for x in (f"Primary clinician: {p.primary_clinician}" if p.primary_clinician else "",
                        f"Pharmacy: {p.pharmacy}" if p.pharmacy else "") if x]
    if care:
        w.text("   ".join(care), size=9.0, color=_GRAY, gap=1)
    w.rule()

    # Allergies: the one fact that must never be missed or misread.
    if p.allergies:
        _section(w, "ALLERGIES", _RED)
        for a in p.allergies:
            extra = ", ".join(x for x in (a.reaction, a.severity) if x)
            w.text(f"{a.substance}" + (f"  -  {extra}" if extra else ""),
                   size=10, bold=True, color=_RED, indent=6, gap=1)
    elif p.no_known_allergies:
        _section(w, "ALLERGIES")
        w.text("No known allergies (patient-reported)", size=10, indent=6, gap=1)
    else:
        _section(w, "ALLERGIES", _AMBER)
        w.text("Not recorded - please ask the patient.", size=10, bold=True, color=_AMBER, indent=6, gap=1)

    if p.conditions:
        _section(w, "CONDITIONS")
        w.text("; ".join(
            c.name + (f" (since {c.since})" if c.since else "") + (f" - {c.notes}" if c.notes else "")
            for c in p.conditions), size=9.5, indent=6, gap=1)
    if p.other_info:
        _section(w, "ALSO IMPORTANT")
        w.text(p.other_info, size=9.5, indent=6, gap=1)

    # Current list.
    by_id = {r.id: r for r in d.records}
    active = [i for i in d.items if i.status == ItemStatus.active]
    active.sort(key=lambda i: (i.kind != RecordKind.medicine, (i.canonical_name or i.name).lower()))
    _section(w, f"CURRENT MEDICINES & SUPPLEMENTS ({len(active)})")
    if active:
        prescribers = [p for p in (_prescriber(i, by_id) for i in active) if p]
        usual = max(set(prescribers), key=prescribers.count) if prescribers else None
        if usual and prescribers.count(usual) >= max(3, len(active) // 2):
            w.text(f"Most entries from {usual}; others noted under Source.", size=8.0,
                   color=_GRAY, indent=6, gap=1)
        else:
            usual = None
        from app.between_visits import outside_reason, usual_prescriber

        own = usual_prescriber(p, d.items, by_id)
        rows = []
        for i in active:
            flag = "DOCUMENT SAYS STOPPED - confirm" if documents_say_stopped(i, d.records) else ""
            if not flag and outside_reason(i, by_id, p, own):
                flag = "Outside prescriber"
            name = _short_name(i) + (" (supplement)" if i.kind == RecordKind.supplement else "")
            rows.append(([name, i.dosage or "-", i.frequency or "-", i.purpose or "-",
                          _source_of(i, by_id, usual), flag],
                         _RED if flag else None))
        _table(w, margin, text_w,
               [("Name", .25), ("Dose", .12), ("How often", .16), ("For", .17),
                ("Source", .13), ("Flag", .17)],
               rows)
    else:
        w.text("No current medicines or supplements recorded.", size=9.5, color=_GRAY, indent=6)

    # Since the last visit, when one is marked; otherwise recent changes.
    if d.since and d.since.get("visit"):
        _since_section(w, d.since)
    else:
        _recent_changes(w, d)
        if d.since and d.since.get("outside_care"):
            _section(w, "CARE FROM OTHERS (PATIENT-REPORTED)", _RED)
            for c in d.since["outside_care"]:
                _care_line(w, c)

    # Symptoms.
    if d.symptoms:
        _section(w, "WHAT THE PATIENT HAS NOTICED")
        for line in symptom_summary(d.symptoms)[:6]:
            w.text(line, size=9.0, indent=6, gap=0.5)

    # Agenda.
    flagged = [f for f in d.findings if f.severity in (FindingSeverity.major, FindingSeverity.moderate)]
    if flagged or d.open_questions:
        _section(w, "TO DISCUSS")
        for f in flagged[:6]:
            tag = "IMPORTANT" if f.severity == FindingSeverity.major else "worth asking"
            w.text(f"[{tag}] {f.title} ({', '.join(f.involved)})", size=9.0,
                   color=_RED if f.severity == FindingSeverity.major else _BLACK, indent=6, gap=0.5)
        for q in d.open_questions[:4]:
            w.text(f"Patient's question: {q}", size=9.0, indent=6, gap=0.5)

    w.space(4)
    w.text("Supporting detail follows: screening findings, every entry as read from the patient's "
           "documents with reading confidence, lab results, and symptom history.",
           size=8.0, color=_GRAY)


def _care_line(w, c: dict) -> None:
    acute = {"er", "hospital"} & set(c.get("kinds") or [])
    when = c.get("when") or (c.get("recorded") or "")[:10]
    text = f"{when}  {c['label']}" + (f' - "{c["note"]}"' if c.get("note") else "")
    w.text(text, size=9.0, bold=bool(acute), color=_RED if acute else _BLACK, indent=6, gap=0.5)


def _since_section(w, s: dict) -> None:
    v = s["visit"]
    head = f"SINCE THE LAST VISIT ({v['date']}" + (f", {v['clinician']}" if v.get("clinician") else "") + ")"
    _section(w, head)
    wrote = False
    if s.get("outside_care"):
        w.text("Care from others (patient-reported):", size=9.0, bold=True, color=_RED, indent=6, gap=0.5)
        for c in s["outside_care"]:
            _care_line(w, c)
        wrote = True
    word = {"added": "Added", "stopped": "Stopped", "changed": "Changed"}
    for m in s.get("meds", [])[:10]:
        bits = [f"{word[m['change']]}: {m['name']}"]
        if m.get("detail"):
            bits.append(m["detail"])
        if m.get("outside"):
            bits.append(f"OUTSIDE - {m['outside']}")
        elif m.get("who"):
            bits.append(m["who"])
        w.text(" - ".join(bits), size=9.0, color=_RED if m.get("outside") else _BLACK,
               indent=6, gap=0.5)
        wrote = True
    for f in s.get("new_findings", [])[:5]:
        tag = "NEW, IMPORTANT" if f["severity"] == FindingSeverity.major.value else "New"
        extra = " - involves an outside medicine" if f.get("involves_outside") else ""
        w.text(f"[{tag}] {f['title']} ({', '.join(f['involved'])}){extra}", size=9.0,
               color=_RED if f["severity"] == FindingSeverity.major.value else _BLACK, indent=6, gap=0.5)
        wrote = True
    if not wrote:
        w.text("No medicine changes, outside care or new findings recorded.", size=9.0,
               color=_GRAY, indent=6)


def _recent_changes(w, d: FrontSheetData) -> None:
    cutoff = datetime.utcnow() - timedelta(days=d.changes_window_days)
    changes = [e for e in d.history
               if e.action in ("created", "stopped", "reactivated", "updated") and e.timestamp >= cutoff]
    changes.sort(key=lambda e: e.timestamp, reverse=True)
    _section(w, f"CHANGES IN THE LAST {d.changes_window_days} DAYS")
    if changes:
        word = {"created": "Added", "stopped": "Stopped", "reactivated": "Restarted", "updated": "Changed"}
        for e in changes[:8]:
            name = e.item_snapshot.canonical_name or e.item_snapshot.name
            detail = f" - {e.detail}" if e.action == "updated" and e.detail else ""
            w.text(f"{e.timestamp:%Y-%m-%d}  {word[e.action]}: {name}{detail}", size=9.0, indent=6, gap=0.5)
        if len(changes) > 8:
            w.text(f"... and {len(changes) - 8} more (full history on request).", size=8.5,
                   color=_GRAY, indent=6)
    else:
        w.text("None recorded.", size=9.0, color=_GRAY, indent=6)


# --- emergency wallet card ----------------------------------------------------


def build_card_pdf(profile: HealthProfile, items: list[MedListItem]) -> bytes:
    """Two panels side by side on a letter page: cut out, fold, keep in a wallet."""
    doc = fitz.open()
    W, H = fitz.paper_size("letter")
    page = doc.new_page(width=W, height=H)
    pw, ph = 3.5 * 72, 5.0 * 72
    x0, y0 = (W - 2 * pw) / 2, 54
    panels = [fitz.Rect(x0, y0, x0 + pw, y0 + ph), fitz.Rect(x0 + pw, y0, x0 + 2 * pw, y0 + ph)]
    for r in panels:
        page.draw_rect(r, color=_GRAY, width=0.6, dashes="[3 3] 0")
    page.insert_text((x0, y0 - 10), "Cut along the dashed line, fold in the middle.",
                     fontname="helv", fontsize=8, color=_GRAY)

    def writer(rect):
        state = {"y": rect.y0 + 12}

        def line(text, size=8.5, bold=False, color=_BLACK, gap=1.5, indent=0.0):
            font = "hebo" if bold else "helv"
            for ln in _wrap(text, font, size, rect.width - 20 - indent):
                if state["y"] + size > rect.y1 - 8:
                    return
                page.insert_text((rect.x0 + 10 + indent, state["y"] + size), ln,
                                 fontname=font, fontsize=size, color=color)
                state["y"] += size * 1.2
            state["y"] += gap

        def bar(text, color):
            page.draw_rect(fitz.Rect(rect.x0 + 6, state["y"], rect.x1 - 6, state["y"] + 15),
                           color=None, fill=color)
            page.insert_text((rect.x0 + 10, state["y"] + 11), text, fontname="hebo",
                             fontsize=9, color=(1, 1, 1))
            state["y"] += 19
        return line, bar

    line, bar = writer(panels[0])
    bar("MEDICAL INFORMATION", (0.72, 0.11, 0.11))
    line(profile.full_name or "Name: ____________________", size=12, bold=True)
    if profile.date_of_birth:
        line(f"Date of birth: {profile.date_of_birth}", size=9)
    line("ALLERGIES", size=8, bold=True, color=_RED, gap=0.5)
    if profile.allergies:
        for a in profile.allergies:
            line(a.substance + (f" ({a.reaction})" if a.reaction else ""), size=9.5, bold=True,
                 color=_RED, indent=4, gap=0.5)
    else:
        line("No known allergies" if profile.no_known_allergies else "Not recorded",
             size=9.5, indent=4)
    line("", gap=2)
    if profile.conditions:
        line("CONDITIONS", size=8, bold=True, gap=0.5)
        line(", ".join(c.name for c in profile.conditions), size=9, indent=4)
    if profile.other_info:
        line("ALSO IMPORTANT", size=8, bold=True, gap=0.5)
        line(profile.other_info, size=8.5, indent=4)
    if profile.emergency_contacts:
        line("IN AN EMERGENCY CALL", size=8, bold=True, gap=0.5)
        for c in profile.emergency_contacts:
            rel = f" ({c.relationship})" if c.relationship else ""
            line(f"{c.name}{rel}  {c.phone or ''}", size=9, indent=4, gap=0.5)
    if profile.primary_clinician:
        line(f"Doctor: {profile.primary_clinician}", size=8.5)
    if profile.pharmacy:
        line(f"Pharmacy: {profile.pharmacy}", size=8.5)

    line, bar = writer(panels[1])
    active = [i for i in items if i.status == ItemStatus.active]
    active.sort(key=lambda i: (i.kind != RecordKind.medicine, (i.canonical_name or i.name).lower()))
    bar(f"CURRENT MEDICINES ({len(active)})", (0.15, 0.25, 0.55))
    size = 8.5 if len(active) <= 14 else 7.2 if len(active) <= 22 else 6.4
    for i in active:
        detail = " ".join(x for x in (i.dosage, i.frequency) if x)
        sup = " [supplement]" if i.kind == RecordKind.supplement else ""
        line(f"{i.canonical_name or i.name}{sup}" + (f" - {detail}" if detail else ""),
             size=size, gap=0.3)
    line("", gap=2)
    line(f"Updated {date.today().isoformat()}. Verify with the patient or pharmacy.",
         size=7, color=_GRAY)

    out = doc.tobytes()
    doc.close()
    return out
