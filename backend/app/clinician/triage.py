"""Triage for the clinician panel: a fixed, readable rule list, not a model.

Each patient gets the highest tier any single reason earns, and every reason
is returned so the clinician can see (and disagree with) why. Triage only
orders the list; it never hides anyone.

Tiers, from the plan:
  urgent  - new major interaction or allergy match; ER visit or hospital
            stay; a new high-risk medicine from outside the practice; a
            symptom at 8+ or up 3+ points
  week    - new moderate interaction; any medicine change from outside the
            practice; other outside care; a symptom getting worse
  visit   - new minor findings; new supplements; changes by the patient's
            own clinician; new mild symptoms; questions to ask
  stable  - nothing new since the last review
"""

from __future__ import annotations

from app.interactions.knowledge_base import ANTICOAGULANT, OPIOID

TIERS = ("urgent", "week", "visit", "stable")
TIER_LABELS = {"urgent": "Urgent", "week": "This week", "visit": "At visit", "stable": "Stable"}
_RANK = {t: n for n, t in enumerate(TIERS)}

HIGH_RISK_TERMS = tuple(ANTICOAGULANT) + tuple(OPIOID) + ("insulin", "digoxin", "methotrexate")


def is_high_risk(name: str) -> bool:
    n = (name or "").lower()
    return any(t in n for t in HIGH_RISK_TERMS)


def _short(iso: str | None) -> str:
    if iso and len(iso) >= 10 and iso[4] == "-":
        return f"{int(iso[5:7])}/{int(iso[8:10])}"
    return iso or ""


def item_keys(summary: dict) -> dict[str, dict]:
    """Stable keys for each since-last-visit item, so the clinician can
    accept, dismiss or mark one 'ask patient'."""
    keys: dict[str, dict] = {}
    for c in summary["outside_care"]:
        keys[f"care:{c['id']}"] = c
    for m in summary["meds"]:
        keys[f"med:{m['id']}:{m['change']}"] = m
    for f in summary["new_findings"]:
        keys[f"finding:{f['title']}|{'+'.join(f['involved'])}"] = f
    for s in summary["symptoms"]:
        keys[f"sym:{s['name'].lower()}"] = s
    return keys


def reasons_for(summary: dict, actions: dict[str, str] | None = None,
                open_questions: list[str] | None = None) -> list[dict]:
    """Every reason this patient is not Stable, highest tier first. Items the
    clinician accepted or dismissed no longer count; 'ask patient' ones drop
    to At visit, where they sit on the agenda."""
    actions = actions or {}
    out: list[dict] = []

    def add(key: str, tier: str, text: str) -> None:
        act = actions.get(key)
        if act in ("accepted", "dismissed"):
            return
        if act == "ask":
            tier = "visit"
        out.append({"key": key, "tier": tier, "text": text, "action": act})

    for c in summary["outside_care"]:
        acute = {"er", "hospital"} & set(c["kinds"])
        when = _short(c.get("when")) or _short(c.get("recorded"))
        where = f" ({c['where']})" if c.get("where") else ""
        if "hospital" in c["kinds"]:
            text = f"Hospital stay {when}{where}"
        elif "er" in c["kinds"]:
            text = f"ER visit {when}{where}"
        elif "urgent_care" in c["kinds"]:
            text = f"Urgent care {when}{where}"
        else:
            text = f"Saw another doctor {when}{where}"
        add(f"care:{c['id']}", "urgent" if acute else "week", text)

    for f in summary["new_findings"]:
        sev = f["severity"]
        tier = "urgent" if sev == "major" else "week" if sev == "moderate" else "visit"
        label = "allergy match" if f["category"] == "allergy" else "interaction"
        extra = " - involves an outside medicine" if f.get("involves_outside") else ""
        add(f"finding:{f['title']}|{'+'.join(f['involved'])}", tier,
            f"New {label}: {f['title']}{extra}")

    for m in summary["meds"]:
        key = f"med:{m['id']}:{m['change']}"
        verb = {"added": "Started", "stopped": "Stopped", "changed": "Changed"}[m["change"]]
        # Who prescribed it, not who stopped it: only said for starts and changes.
        who = f" by {m['who']}" if m.get("who") and m["change"] != "stopped" else ""
        if m.get("outside"):
            if m["change"] != "stopped" and is_high_risk(m["name"]):
                add(key, "urgent", f"High-risk medicine from outside the practice: {m['name']}{who}")
            else:
                add(key, "week", f"{verb} outside the practice: {m['name']}{who}")
        elif m["kind"] == "supplement" and m["change"] == "added":
            add(key, "visit", f"New supplement: {m['name']}")
        else:
            add(key, "visit", f"{verb}: {m['name']}{who}")

    for s in summary["symptoms"]:
        a, b = s["from"], s["to"]
        if b is None:
            continue
        rise = (b - a) if a is not None else 0
        trend = f"{a}→{b}/10" if a is not None and a != b else f"{b}/10"
        key = f"sym:{s['name'].lower()}"
        if b >= 8 or rise >= 3:
            add(key, "urgent", f"{s['name']} {trend}")
        elif rise > 0 or (s["new"] and b >= 5):
            add(key, "week", f"{s['name']} {trend}" + (" (new)" if s["new"] else ""))
        elif s["new"]:
            add(key, "visit", f"New symptom: {s['name']} {trend}")

    for q in open_questions or []:
        out.append({"key": None, "tier": "visit", "text": f"Patient asks: {q}", "action": None})

    out.sort(key=lambda r: _RANK[r["tier"]])
    return out


def tier_of(reasons: list[dict]) -> str:
    return reasons[0]["tier"] if reasons else "stable"
