# Medical Concierge — Ingestion MVP (backend)

Multimodal medicine & supplement ingestion agents. See
`../docs/MVP_INGESTION_AGENTS.md` for the design rationale and
`../docs/ARCHITECTURE.md` for the full system plan this fits into.

## Setup

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
echo "ANTHROPIC_API_KEY=sk-ant-your-key-here" > .env   # the one required setting
```

## Run

```bash
source .venv/bin/activate
uvicorn app.main:app --reload --port 8000
```

Open http://localhost:8000 — upload a PDF, or a photo of a prescription,
handwritten note, or medicine/supplement bottle. Extracted records are
normalized against RxNorm and stored, encrypted, in the local SQLite file
(`medconcierge.sqlite3` by default) or in Postgres when `DATABASE_URL` is
set. Set a key first: `python -m app.storage ensure-key` adds one to `.env`.
See `docs/DATABASE.md`.

Export everything at any time from the UI, or directly:

```bash
curl http://localhost:8000/api/export?format=pdf -o summary.pdf   # clinician-readable
curl http://localhost:8000/api/export?format=csv -o export.csv
curl http://localhost:8000/api/export?format=json -o export.json
```

## Test

```bash
pytest                                   # on SQLite
TEST_DATABASE_URL=postgresql://... pytest # on Postgres
```

Or both, in Docker, from the repo root:
`docker compose -f docker-compose.test.yml run --rm tests`.

Tests mock the Anthropic vision call and the RxNorm HTTP client, so they run
without network access or an API key. Running the app itself requires a real
`ANTHROPIC_API_KEY` and outbound HTTPS access to `rxnav.nlm.nih.gov`.

## Docker / self-hosted deployment

For a real (non-dev) deployment behind a reverse proxy, see
[`../deploy/README.md`](../deploy/README.md) — `docker compose up` runs this
app plus a Caddy TLS-terminating proxy, matching the hosting recommendation
in `docs/ARCHITECTURE.md` section 7 (self-hosted, LAN/VPN-only).

## Notes

- This is an MVP for the ingestion agents specifically — no diagnosis gap
  analysis yet (see `docs/ARCHITECTURE.md` build order).
- **Sign-in:** one household account, created on the first visit. Every
  `/api` route needs it, and every change must come from the app's own page
  (same-origin check plus a CSRF token), so a link or form on another website
  can't alter or erase the record. Rules: `app/auth/guard.py`. Forgot the
  password: `python -m app.auth reset-password`. Tests sign in through the
  real flow with `tests/conftest.py::sign_in`.
- Storage is plain, unencrypted SQLite. Do not put real medical data on a
  shared/multi-user machine with this as-is — see
  `docs/ARCHITECTURE.md` section 5 before any real use.
