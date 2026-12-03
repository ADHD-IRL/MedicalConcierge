"""API for the clinician prototype. Demo data only: these endpoints never
read a household record."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.clinician.demo import get_panel

router = APIRouter(prefix="/clinician/demo")


class ActionRequest(BaseModel):
    key: str = Field(..., min_length=3, max_length=400)
    action: str | None = Field(None, pattern="^(accepted|ask|dismissed)$")


@router.get("/panel")
def panel():
    return get_panel().panel()


@router.get("/patients/{rid}")
def patient(rid: str):
    try:
        return get_panel().patient(rid)
    except KeyError:
        raise HTTPException(status_code=404, detail="No such demo resident.")


@router.post("/patients/{rid}/action")
def set_action(rid: str, body: ActionRequest):
    try:
        get_panel().set_action(rid, body.key, body.action)
    except KeyError:
        raise HTTPException(status_code=404, detail="No such demo resident.")
    except ValueError:
        raise HTTPException(status_code=422, detail="That item isn't on this resident's list.")
    return get_panel().patient(rid)


@router.post("/patients/{rid}/reviewed")
def mark_reviewed(rid: str):
    try:
        get_panel().mark_reviewed(rid)
    except KeyError:
        raise HTTPException(status_code=404, detail="No such demo resident.")
    return get_panel().patient(rid)


@router.post("/reset")
def reset():
    get_panel().reset()
    return {"ok": True}
