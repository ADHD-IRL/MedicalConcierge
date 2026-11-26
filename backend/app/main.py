from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.routes import router
from app.auth.guard import AuthGuard, announce_setup_if_needed
from app.auth.routes import router as auth_router
from app.storage.maintenance import prepare_storage


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Opens the database and checks the encryption key; a problem with either
    # stops startup with one plain sentence rather than failing every request.
    prepare_storage()
    # Prints the first-run setup code to the log until the sign-in exists.
    announce_setup_if_needed()
    yield


app = FastAPI(title="Medical Concierge", lifespan=lifespan)

# Every request passes the sign-in and cross-site checks first. See
# app/auth/guard.py for the rules.
app.add_middleware(AuthGuard)

# The same router is served at both paths. `/api` is what the bundled web UI
# has always used and keeps working unchanged; `/api/v1` is the versioned
# contract a native client should target, so that a future breaking change can
# ship as `/api/v2` without stranding installed apps. See docs/APP_ROADMAP.md.
app.include_router(router, prefix="/api")
app.include_router(router, prefix="/api/v1")
app.include_router(auth_router, prefix="/api")
app.include_router(auth_router, prefix="/api/v1")

_static_dir = Path(__file__).resolve().parent.parent / "static"
app.mount("/", StaticFiles(directory=_static_dir, html=True), name="static")
