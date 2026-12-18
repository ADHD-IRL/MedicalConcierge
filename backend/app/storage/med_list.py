"""Curated medication/supplement list with append-only history and named
baselines, in the same database as the raw records. Every payload is sealed
with the app's key (app/storage/crypto.py); tables are in app/storage/schema.py.

Design rules:
- History is append-only: every mutation writes an event with a full item
  snapshot. Nothing in `list_history` is ever updated or deleted.
- Items are never hard-deleted; "I no longer take this" is status=stopped,
  which preserves it for baseline comparison and the historical record.
- Ingestion may only CREATE items or log 'observed' events - it never
  overwrites fields the user may have edited on screen.
"""

from __future__ import annotations

import json
from datetime import datetime

from app.storage.base import SealedStore
from app.schemas import (
    Baseline,
    BaselineDiff,
    CareCheckin,
    Visit,
    ChangedItem,
    FieldChange,
    ItemStatus,
    ListHistoryEvent,
    MedListItem,
    HealthProfile,
    NormalizedRecord,
    SymptomReport,
)

EDITABLE_FIELDS = ("name", "dosage", "frequency", "notes", "purpose", "prescriber", "status")
_COMPARED_FIELDS = ("name", "dosage", "frequency", "status", "notes")


def _match_key(kind: str, ingredient_rxcui: str | None, rxcui: str | None, name: str) -> str:
    """Identity used to decide 'is this the same medicine'. Preference order:
    ingredient RxCUI (brand and generic share it - 'Eliquis' and 'apixaban'
    must be ONE item), then the concept RxCUI, then the lowercased name."""
    if ingredient_rxcui:
        return f"{kind}:ing:{ingredient_rxcui}"
    if rxcui:
        return f"{kind}:rxcui:{rxcui}"
    return f"{kind}:name:{name.strip().lower()}"


class MedListStore(SealedStore):
    """`target` is a Postgres URL or a SQLite file path."""

    # --- reads ---------------------------------------------------------------

    def list_items(self, include_stopped: bool = True) -> list[MedListItem]:
        query = "SELECT id, payload FROM list_items"
        if not include_stopped:
            query += " WHERE status = 'active'"
        with self._connect() as conn:
            rows = conn.execute(query).fetchall()
        items = [MedListItem.model_validate(json.loads(p)) for p in self._payloads("list_items", rows)]
        items.sort(key=lambda i: (i.status.value, (i.canonical_name or i.name).lower()))
        return items

    def get_item(self, item_id: str) -> MedListItem | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, payload FROM list_items WHERE id = ?", (item_id,)
            ).fetchone()
        return MedListItem.model_validate(json.loads(self._payloads("list_items", [row])[0])) if row else None

    def history(self, item_id: str | None = None) -> list[ListHistoryEvent]:
        query, params = "SELECT id, payload FROM list_history", ()
        if item_id:
            query += " WHERE item_id = ?"
            params = (item_id,)
        query += " ORDER BY timestamp DESC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [ListHistoryEvent.model_validate(json.loads(p)) for p in self._payloads("list_history", rows)]

    def list_baselines(self) -> list[Baseline]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, payload FROM baselines ORDER BY created_at"
            ).fetchall()
        return [Baseline.model_validate(json.loads(p)) for p in self._payloads("baselines", rows)]

    def get_baseline(self, baseline_id: str) -> Baseline | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, payload FROM baselines WHERE id = ?", (baseline_id,)
            ).fetchone()
        return Baseline.model_validate(json.loads(self._payloads("baselines", [row])[0])) if row else None

    # --- writes --------------------------------------------------------------

    def _save_item(self, conn, item: MedListItem) -> None:
        conn.execute(
            "INSERT INTO list_items (id, status, match_key, payload) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET status = excluded.status, "
            "match_key = excluded.match_key, payload = excluded.payload",
            (
                item.id,
                item.status.value,
                # A keyed fingerprint, not the medicine's name or RxCUI.
                self._keys.blind_index(_match_key(
                    item.kind.value, item.ingredient_rxcui, item.rxcui,
                    item.canonical_name or item.name)),
                self._seal("list_items", "payload", item.id, item.model_dump_json()),
            ),
        )

    def _log(self, conn, item: MedListItem, action: str, detail: str) -> None:
        event = ListHistoryEvent(item_id=item.id, action=action, detail=detail, item_snapshot=item)
        conn.execute(
            "INSERT INTO list_history (id, item_id, timestamp, payload) VALUES (?, ?, ?, ?)",
            (event.id, event.item_id, event.timestamp.isoformat(),
             self._seal("list_history", "payload", event.id, event.model_dump_json())),
        )

    def add_item(self, item: MedListItem, detail: str = "Added manually") -> MedListItem:
        with self._connect() as conn:
            self._save_item(conn, item)
            self._log(conn, item, "created", detail)
        self._ensure_original_baseline()
        return item

    def update_item(self, item_id: str, updates: dict) -> MedListItem:
        item = self.get_item(item_id)
        if item is None:
            raise KeyError(item_id)

        changes: list[str] = []
        action = "updated"
        for field in EDITABLE_FIELDS:
            if field not in updates or updates[field] is None:
                continue
            new_value = updates[field]
            old_value = getattr(item, field)
            old_str = old_value.value if isinstance(old_value, ItemStatus) else old_value
            if str(new_value) == (old_str or ""):
                continue
            if field == "status":
                new_status = ItemStatus(new_value)
                action = "stopped" if new_status == ItemStatus.stopped else "reactivated"
                item.status = new_status
            else:
                setattr(item, field, new_value or None)
            changes.append(f"{field}: '{old_str or ''}' -> '{new_value}'")

        if not changes:
            return item

        item.updated_at = datetime.utcnow()
        with self._connect() as conn:
            self._save_item(conn, item)
            self._log(conn, item, action, "; ".join(changes))
        return item

    def sync_from_records(self, records: list[NormalizedRecord]) -> list[MedListItem]:
        """Called after every ingest. Creates list items for medicines/
        supplements not yet on the list; for ones already present, appends an
        'observed' history event (never overwriting user-edited fields)."""

        existing = {
            _match_key(i.kind.value, i.ingredient_rxcui, i.rxcui, i.canonical_name or i.name): i
            for i in self.list_items()
        }
        created: list[MedListItem] = []
        with self._connect() as conn:
            for record in records:
                display = record.normalization.canonical_name or record.extracted.name_as_written
                key = _match_key(
                    record.kind.value,
                    record.normalization.ingredient_rxcui,
                    record.normalization.rxcui,
                    display,
                )
                if key in existing:
                    current = existing[key]
                    seen = []
                    if record.extracted.dosage and record.extracted.dosage != current.dosage:
                        seen.append(f"dose read as '{record.extracted.dosage}' (list says '{current.dosage or '?'}')")
                    if record.extracted.frequency and record.extracted.frequency != current.frequency:
                        seen.append(f"frequency read as '{record.extracted.frequency}' (list says '{current.frequency or '?'}')")
                    detail = f"Seen again in '{record.source_filename}'"
                    if seen:
                        detail += " with differences - " + "; ".join(seen)
                    self._log(conn, current, "observed", detail)
                    continue
                item = MedListItem(
                    kind=record.kind,
                    name=record.extracted.name_as_written,
                    canonical_name=record.normalization.canonical_name,
                    rxcui=record.normalization.rxcui,
                    ingredient_rxcui=record.normalization.ingredient_rxcui,
                    ingredient_name=record.normalization.ingredient_name,
                    dosage=record.extracted.dosage,
                    frequency=record.extracted.frequency,
                    source_record_id=record.id,
                )
                self._save_item(conn, item)
                self._log(conn, item, "created", f"Added from document '{record.source_filename}'")
                existing[key] = item
                created.append(item)
        if created:
            self._ensure_original_baseline()
        return created

    def clear_all(self) -> None:
        """Deletes the entire list, its history, all baselines, and any panel
        reviews. Only called by the reset flow, after the archive PDF has been
        generated."""
        with self._connect() as conn:
            conn.execute("DELETE FROM list_items")
            conn.execute("DELETE FROM list_history")
            conn.execute("DELETE FROM baselines")
            conn.execute("DELETE FROM panel_reviews")
            conn.execute("DELETE FROM observations")
            conn.execute("DELETE FROM chat_messages")
            conn.execute("DELETE FROM symptoms")
            conn.execute("DELETE FROM profile")
            conn.execute("DELETE FROM visits")
            conn.execute("DELETE FROM care_checkins")

    # --- panel reviews -------------------------------------------------------

    def save_panel_review(self, review) -> None:
        """Keeps the most recent completed review so it survives a reload and
        can be turned into a PDF to take to an appointment. Only one is kept -
        a review of a regimen that has since changed is misleading, not useful.

        Observations are deliberately NOT cleared here: answered ones are the
        input that makes the next run converge rather than repeat itself."""
        with self._connect() as conn:
            conn.execute("DELETE FROM panel_reviews")
            conn.execute(
                "INSERT INTO panel_reviews (id, created_at, payload) VALUES (?, ?, ?)",
                (review.id, review.created_at.isoformat(),
                 self._seal("panel_reviews", "payload", review.id, review.model_dump_json())),
            )

    # --- health profile ------------------------------------------------------

    def get_profile(self) -> HealthProfile:
        with self._connect() as conn:
            row = conn.execute("SELECT id, payload FROM profile WHERE id = 'me'").fetchone()
        if not row:
            return HealthProfile()
        return HealthProfile.model_validate(json.loads(self._payloads("profile", [row])[0]))

    def save_profile(self, profile: HealthProfile) -> HealthProfile:
        profile.updated_at = datetime.utcnow()
        if profile.allergies:
            profile.no_known_allergies = False  # a listed allergy wins over "none"
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO profile (id, payload) VALUES ('me', ?) "
                "ON CONFLICT (id) DO UPDATE SET payload = excluded.payload",
                (self._seal("profile", "payload", "me", profile.model_dump_json()),),
            )
        return profile

    # --- symptom reports -----------------------------------------------------

    def add_symptom(self, report: SymptomReport) -> SymptomReport:
        self._put_symptom(report)
        return report

    def _put_symptom(self, report: SymptomReport) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO symptoms (id, created_at, payload) VALUES (?, ?, ?) "
                "ON CONFLICT (id) DO UPDATE SET created_at = excluded.created_at, "
                "payload = excluded.payload",
                (report.id, report.created_at.isoformat(),
                 self._seal("symptoms", "payload", report.id, report.model_dump_json())),
            )

    def list_symptoms(self) -> list[SymptomReport]:
        """Newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, payload FROM symptoms ORDER BY created_at DESC"
            ).fetchall()
        return [SymptomReport.model_validate(json.loads(p)) for p in self._payloads("symptoms", rows)]

    def get_symptom(self, symptom_id: str) -> SymptomReport | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, payload FROM symptoms WHERE id = ?", (symptom_id,)
            ).fetchone()
        if not row:
            return None
        return SymptomReport.model_validate(json.loads(self._payloads("symptoms", [row])[0]))

    def set_symptom_headline(self, symptom_id: str, headline: str) -> None:
        report = self.get_symptom(symptom_id)
        if report is not None:
            report.panel_headline = headline or None
            self._put_symptom(report)

    def delete_symptom(self, symptom_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM symptoms WHERE id = ?", (symptom_id,))
        return cur.rowcount > 0

    # --- visits and between-visit check-ins ----------------------------------

    def add_visit(self, visit: Visit) -> Visit:
        with self._connect() as conn:
            conn.execute("INSERT INTO visits (id, date, payload) VALUES (?, ?, ?) "
                         "ON CONFLICT (id) DO UPDATE SET date = excluded.date, "
                         "payload = excluded.payload",
                         (visit.id, visit.date,
                          self._seal("visits", "payload", visit.id, visit.model_dump_json())))
        return visit

    def list_visits(self) -> list[Visit]:
        """Newest visit date first; same-day visits by when they were marked."""
        with self._connect() as conn:
            rows = conn.execute("SELECT id, payload FROM visits").fetchall()
        visits = [Visit.model_validate(json.loads(p)) for p in self._payloads("visits", rows)]
        visits.sort(key=lambda v: (v.date, v.created_at), reverse=True)
        return visits

    def delete_visit(self, visit_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM visits WHERE id = ?", (visit_id,))
        return cur.rowcount > 0

    def add_checkin(self, checkin: CareCheckin) -> CareCheckin:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO care_checkins (id, created_at, payload) VALUES (?, ?, ?) "
                "ON CONFLICT (id) DO UPDATE SET created_at = excluded.created_at, "
                "payload = excluded.payload",
                (checkin.id, checkin.created_at.isoformat(),
                 self._seal("care_checkins", "payload", checkin.id, checkin.model_dump_json())))
        return checkin

    def list_checkins(self) -> list[CareCheckin]:
        """Newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, payload FROM care_checkins ORDER BY created_at DESC").fetchall()
        return [CareCheckin.model_validate(json.loads(p))
                for p in self._payloads("care_checkins", rows)]

    # --- conversation ---------------------------------------------------------
    #
    # owner_id is carried from the first version of this table rather than
    # added later: it is the one column that is painful to retrofit, and it
    # costs nothing while there is exactly one owner. See docs/APP_ROADMAP.md.

    def save_chat_turn(self, turn, owner_id: str = "local") -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO chat_messages (id, owner_id, role, created_at, payload) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (id) DO UPDATE SET owner_id = excluded.owner_id, "
                "role = excluded.role, created_at = excluded.created_at, "
                "payload = excluded.payload",
                (turn.id, owner_id, turn.role.value, turn.created_at.isoformat(),
                 self._seal("chat_messages", "payload", turn.id, turn.model_dump_json())),
            )

    def chat_history(self, owner_id: str = "local", limit: int = 100):
        from app.assistant.schemas import AssistantTurn

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, payload FROM chat_messages WHERE owner_id = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (owner_id, limit),
            ).fetchall()
        turns = [AssistantTurn.model_validate(json.loads(p)) for p in self._payloads("chat_messages", rows)]
        turns.reverse()  # oldest first, the order a conversation reads in
        return turns

    def get_chat_turn(self, turn_id: str):
        from app.assistant.schemas import AssistantTurn

        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, payload FROM chat_messages WHERE id = ?", (turn_id,)
            ).fetchone()
        return AssistantTurn.model_validate(json.loads(self._payloads("chat_messages", [row])[0])) if row else None

    def clear_chat(self, owner_id: str = "local") -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM chat_messages WHERE owner_id = ?", (owner_id,))

    # --- tracked observations ------------------------------------------------

    def save_observations(self, observations) -> None:
        if not observations:
            return
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO observations (id, status, created_at, payload) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT (id) DO UPDATE SET status = excluded.status, "
                "created_at = excluded.created_at, payload = excluded.payload",
                [(o.id, o.status.value, o.created_at.isoformat(),
                  self._seal("observations", "payload", o.id, o.model_dump_json()))
                 for o in observations],
            )

    def list_observations(self):
        from app.panel.schemas import TrackedObservation

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, payload FROM observations ORDER BY created_at DESC"
            ).fetchall()
        return [TrackedObservation.model_validate(json.loads(p)) for p in self._payloads("observations", rows)]

    def get_observation(self, observation_id: str):
        from app.panel.schemas import TrackedObservation

        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, payload FROM observations WHERE id = ?", (observation_id,)
            ).fetchone()
        return TrackedObservation.model_validate(json.loads(self._payloads("observations", [row])[0])) if row else None

    def update_observation(self, observation) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE observations SET status = ?, payload = ? WHERE id = ?",
                (observation.status.value,
                 self._seal("observations", "payload", observation.id, observation.model_dump_json()),
                 observation.id),
            )

    def latest_panel_review(self):
        from app.panel.schemas import PanelReview

        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, payload FROM panel_reviews ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        return PanelReview.model_validate(json.loads(self._payloads("panel_reviews", [row])[0])) if row else None

    # --- baselines -----------------------------------------------------------

    def create_baseline(self, name: str) -> Baseline:
        baseline = Baseline(name=name, items=self.list_items())
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO baselines (id, created_at, payload) VALUES (?, ?, ?)",
                (baseline.id, baseline.created_at.isoformat(),
                 self._seal("baselines", "payload", baseline.id, baseline.model_dump_json())),
            )
        return baseline

    def _ensure_original_baseline(self) -> None:
        if not self.list_baselines():
            self.create_baseline("Original baseline")

    def compare_to_baseline(self, baseline_id: str) -> BaselineDiff:
        baseline = self.get_baseline(baseline_id)
        if baseline is None:
            raise KeyError(baseline_id)
        return diff_against(baseline, self.list_items())


def diff_against(baseline: Baseline, items: list[MedListItem]) -> BaselineDiff:
    """Net change of the list since a snapshot. Pure, so the clinician demo
    can use it on records that never touch a database."""
    current = {i.id: i for i in items}
    base = {i.id: i for i in baseline.items}

    # Only active newcomers count as "added"; an item that was both added
    # and stopped since the baseline is a net no-op for comparison.
    added = [
        i for item_id, i in current.items()
        if item_id not in base and i.status == ItemStatus.active
    ]
    stopped: list[MedListItem] = []
    changed: list[ChangedItem] = []
    unchanged = 0

    for item_id, base_item in base.items():
        now = current.get(item_id)
        if now is None:
            continue  # items are never hard-deleted; defensive only
        if now.status == ItemStatus.stopped and base_item.status == ItemStatus.active:
            stopped.append(now)
            continue
        field_changes = [
            FieldChange(
                field=f,
                before=_as_str(getattr(base_item, f)),
                after=_as_str(getattr(now, f)),
            )
            for f in _COMPARED_FIELDS
            if _as_str(getattr(base_item, f)) != _as_str(getattr(now, f))
        ]
        if field_changes:
            changed.append(ChangedItem(item=now, changes=field_changes))
        else:
            unchanged += 1

    return BaselineDiff(
        baseline_id=baseline.id,
        baseline_name=baseline.name,
        baseline_created_at=baseline.created_at,
        added=added,
        stopped=stopped,
        changed=changed,
        unchanged_count=unchanged,
    )


def _as_str(value) -> str | None:
    if value is None:
        return None
    return value.value if isinstance(value, ItemStatus) else str(value)


def item_to_record(item: MedListItem) -> NormalizedRecord:
    """Adapts a curated list item to the NormalizedRecord shape the screening
    engine and PDF builder consume. Curated items are user-confirmed, so they
    carry full confidence."""

    from app.schemas import ExtractedItem, RxNormMatch, SourceType

    return NormalizedRecord(
        id=item.id,
        kind=item.kind,
        extracted=ExtractedItem(
            raw_text=item.notes or item.name,
            name_as_written=item.name,
            dosage=item.dosage,
            frequency=item.frequency,
            source_type=SourceType.other,
            extraction_confidence=1.0,
            ambiguities=[],
        ),
        normalization=RxNormMatch(
            rxcui=item.rxcui,
            canonical_name=item.canonical_name,
            ingredient_rxcui=item.ingredient_rxcui,
            ingredient_name=item.ingredient_name,
            match_score=100.0 if item.canonical_name else 0.0,
            normalization_confidence=1.0 if item.canonical_name else 0.0,
            source="med_list",
        ),
        overall_confidence=1.0,
        needs_review=False,
        source_filename="medication list",
        created_at=item.created_at,
    )
