import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app import backup
from app.api.routes import router
from app.config import get_settings
from app.people import PersonContext
from app.auth.guard import AuthGuard, announce_setup_if_needed
from app.auth.routes import router as auth_router
from app.clinician.routes import router as clinician_router
from app.storage.maintenance import prepare_storage


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Opens the database and checks the encryption key; a problem with either
    # stops startup with one plain sentence rather than failing every request.
    prepare_storage()
    # Prints the first-run setup code to the log until the sign-in exists.
    announce_setup_if_needed()
    stop = asyncio.Event()
    task = None
    unsupported = backup.unsupported_reason()
    if unsupported is not None:
        # Don't send a Postgres deployment off to set up a SQLite backup.
        logging.getLogger("medconcierge.backup").warning("Backups are OFF: %s", unsupported)
    elif get_settings().backup_key:
        task = asyncio.create_task(backup.scheduler(stop))
    else:
        logging.getLogger("medconcierge.backup").warning(
            "Backups are OFF: no BACKUP_KEY. Run: python -m app.backup init")
    yield
    stop.set()
    if task is not None:
        task.cancel()


app = FastAPI(title="Medical Concierge", lifespan=lifespan)

# Every request passes the sign-in and cross-site checks first. See
# app/auth/guard.py for the rules.
app.add_middleware(AuthGuard)
# Which family member's record a request is about (app/people.py).
app.add_middleware(PersonContext)

# The same router is served at both paths. `/api` is what the bundled web UI
# has always used and keeps working unchanged; `/api/v1` is the versioned
# contract a native client should target, so that a future breaking change can
# ship as `/api/v2` without stranding installed apps. See docs/APP_ROADMAP.md.
app.include_router(router, prefix="/api")
app.include_router(router, prefix="/api/v1")
app.include_router(auth_router, prefix="/api")
app.include_router(auth_router, prefix="/api/v1")
# Clinician prototype on made-up residents (phase 3); reads no household data.
app.include_router(clinician_router, prefix="/api")

_static_dir = Path(__file__).resolve().parent.parent / "static"
app.mount("/", StaticFiles(directory=_static_dir, html=True), name="static")
