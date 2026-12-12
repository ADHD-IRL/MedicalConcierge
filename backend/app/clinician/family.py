"""What the family sees back from the care team: the "From your care team" card.

The rule from the plan: the family sees outcomes, not the clinician's working.

- Review date and who reviewed.
- What they reported that was seen: outside care, medicine changes, symptoms.
- Plain-language notes the clinician chose to write.
- The questions the clinician wants answered before the visit ("Ask patient").

Triage tiers, severity labels, interaction findings and dismissals stay on the
clinician side. A dismissed item still shows as seen, with no verdict, so the
family never reads "dismissed" as "ignored".

These are pure helpers so the demo (and later the hosted service) share one
definition of what crosses over.
"""

from __future__ import annotations

from datetime import date

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _day(iso: str | None) -> str:
    try:
        d = date.fromisoformat((iso or "")[:10])
    except ValueError:
        return ""
    return f"{_MONTHS[d.month - 1]} {d.day}"


def _names(involved: list[str]) -> str:
    return " and ".join(involved) if len(involved) <= 2 else ", ".join(involved[:-1]) + " and " + involved[-1]


_CARE = (("hospital", "hospital stay"), ("er", "ER visit"), ("urgent_care", "urgent care visit"),
         ("other_doctor", "visit to another doctor"))


def _care(item: dict) -> str:
    """'ER visit at City General ER on Nov 24', from the check-in's own fields."""
    kinds = item.get("kinds") or []
    what = next((name for k, name in _CARE if k in kinds), "outside visit")
    where = f" at {item['where']}" if item.get("where") else ""
    when = _day(item.get("when") or item.get("recorded"))
    return what + where + (f" on {when}" if when else "")


def kind_of(key: str) -> str:
    return key.split(":", 1)[0]


def plain_label(key: str, item: dict) -> str:
    """A short, neutral name for an item, for family eyes."""
    k = kind_of(key)
    if k == "care":
        text = _care(item)
        return text[0].upper() + text[1:]
    if k == "med":
        verb = {"added": "Started", "stopped": "Stopped", "changed": "Dose changed"}.get(item.get("change"), "Changed")
        return f"{verb}: {item['name']}"
    if k == "finding":
        return _names(item.get("involved") or []) + " together"
    if k == "sym":
        return item["name"]
    return key


def default_question(key: str, item: dict) -> str:
    """A starting wording for an 'Ask patient' item. The clinician can edit it."""
    k = kind_of(key)
    if k == "care":
        return f"About the {_care(item)}: what happened, and were any medicines started, stopped or changed?"
    if k == "med":
        name, change = item["name"], item.get("change")
        if change == "stopped":
            return f"Was {name} stopped on purpose, and by whom?"
        if change == "changed":
            return f"About the dose change for {name}: who changed it, and how is it going?"
        return f"About {name}: who started it, and is it still being taken?"
    if k == "finding":
        inv = item.get("involved") or []
        if len(inv) >= 2:
            return f"Are {_names(inv)} both still being taken?"
        return f"Is {inv[0] if inv else 'this medicine'} still being taken, and any reaction to it?"
    if k == "sym":
        return f"How is the {item['name'].lower()} now? Anything that makes it better or worse?"
    return "Anything you'd like the doctor to know?"


def seen_list(items: dict[str, dict]) -> list[str]:
    """What the family reported that the clinician reviewed. Findings are left
    out: their labels are for clinicians, and the family app already shows
    its own interaction check."""
    return [plain_label(k, v) for k, v in items.items() if kind_of(k) in ("care", "med", "sym")]


def open_questions(items: dict[str, dict], actions: dict[str, str], wording: dict[str, str],
                   answers: dict[str, dict]) -> list[dict]:
    out = []
    for k, a in actions.items():
        if a != "ask" or k not in items:
            continue
        out.append({"key": k, "about": plain_label(k, items[k]),
                    "text": wording.get(k) or default_question(k, items[k]),
                    "answer": answers.get(k)})
    return out


def build_update(*, items: dict[str, dict], actions: dict[str, str], notes: dict[str, str],
                 wording: dict[str, str], answers: dict[str, dict], message: str,
                 clinician: str, reviewed_on: str) -> dict:
    """The card's content when the clinician marks the resident reviewed."""
    decisions = [{"about": plain_label(k, items[k]), "text": notes[k].strip()}
                 for k, a in actions.items()
                 if a == "accepted" and k in items and (notes.get(k) or "").strip()]
    answered = [{"question": q["text"], "answer": q["answer"]["text"]}
                for q in open_questions(items, actions, wording, answers) if q["answer"]]
    return {
        "clinician": clinician,
        "reviewed_on": reviewed_on,
        "seen": seen_list(items),
        "decisions": decisions,
        "answered": answered,
        "message": (message or "").strip(),
    }
