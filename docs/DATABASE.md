# The database and its encryption

## Which database

- **Docker (the server setup): Postgres 17**, in the `db` service of
  `docker-compose.yml`. Chosen because it is what `ARCHITECTURE.md` section 5
  planned, it handles several devices and processes at once without file
  locking, it has real backups (`pg_dump`), and it is what a hosted or
  multi-household version would need anyway.
- **The Windows launcher (one PC, no Docker): the SQLite file**
  `backend\medconcierge.sqlite3`, as before. Nothing to install or run.

The same code drives both (`app/storage/db.py`). `DATABASE_URL` set means
Postgres; left empty, the app uses the file at `DB_PATH`.

## What is protected, and how

| Layer | How | Protects against |
|---|---|---|
| The health data itself | Sealed in the app with AES-256-GCM before it is written. Each value is bound to its table, column and row, so it can't be moved to another row unnoticed. | Anyone who gets the database, a backup, a dump or the SQLite file without the key. |
| The connection to Postgres | TLS only (TLS 1.2 or newer). `pg_hba.conf` refuses unencrypted connections; the app uses `sslmode=require`. A certificate is made for each install on first start. | Someone watching traffic between containers or hosts. |
| Access to Postgres | No published port; only the app's internal network. Password (scram-sha-256) from a Docker secret. | Anything else on the machine or network. |
| The disk | Your job: BitLocker, FileVault, LUKS, or an encrypted VPS volume. | A stolen disk with the key on it. |

**Sealed:** every payload (medicines and their notes, history, baselines,
lab results, documents read, chat turns, panel reviews, observations), plus
the document file name and the lab name and date that sat beside them. The
column used to recognise "the same medicine" holds a keyed fingerprint
instead of the name.

**Readable in the database:** row ids, timestamps, kinds (medicine or
supplement), statuses (active or stopped), confidence numbers, and the
sign-in tables (a username, a scrypt password hash, SHA-256 session hashes).
So someone with the database alone can see *how many* items there are and
*when* they changed, but not what they are.

Postgres has no built-in "transparent" disk encryption, which is why the app
seals the data itself, and why disk encryption on the host is still worth
turning on.

## The key

- Docker: `secrets/data_key`, made by `python3 deploy/make-secrets.py`.
  Windows: `DATA_KEY=` in `backend\.env`, made by the launcher on first run.
- It is 32 random bytes in base64. A password won't be accepted.
- **Back it up somewhere separate from the data** (a password manager, a USB
  stick). Without it nothing can be read, including from backups. With it
  and a copy of the database, everything can.
- Never commit it. `secrets/` and `.env` are in `.gitignore`.
- Set `DATA_KEY` or `DATA_KEY_FILE`, not both; the app refuses to guess.
- The app records which key sealed the data and stops at startup, in one
  plain sentence, if the configured key doesn't match.

### Changing the key

1. Put the new key in `DATA_KEY` (Docker: replace `secrets/data_key`) and
   the old one in `DATA_KEY_PREVIOUS` (or `DATA_KEY_PREVIOUS_FILE`).
2. Restart, then run `python -m app.storage rotate-key`
   (Docker: `docker compose exec app python -m app.storage rotate-key`).
3. Remove the old key and restart.

## Commands

```bash
python -m app.storage status          # where the data is, which key, TLS
python -m app.storage generate-key    # a new key
python -m app.storage migrate --from /data/medconcierge.sqlite3
python -m app.storage rotate-key
```

In Docker, prefix with `docker compose exec app`.

## Moving an existing record into Postgres

The first time the new version starts, an older plain-text SQLite file is
encrypted in place on its own (Windows). For Docker, copy it into Postgres:

```bash
docker compose exec app python -m app.storage migrate --from /data/medconcierge.sqlite3
```

It only reads the old file, refuses to copy into a database that already
has data, and checks the row counts afterwards. Every browser signs in
again. Once the app looks right, delete the old file:

```bash
docker compose exec app rm /data/medconcierge.sqlite3
```

## Backups

```bash
docker compose exec db pg_dump -U medconcierge -Fc medconcierge > medconcierge.dump
```

The dump holds only sealed values, but keep it on storage you control. To
restore you need the dump **and** the key.

On Postgres this replaces the app's own backup rather than sitting beside
it. `app/backup.py` snapshots the SQLite file, which nothing writes once
`DATABASE_URL` is set, so with a database configured here it refuses and
says to use `pg_dump` instead of writing one that holds the state from
before the move. Restoring an older `.mcbak` still works: decrypt it with
`python -m app.backup restore`, then bring the file in with `python -m
app.storage migrate`.

## Running the tests on both databases

```bash
docker compose -f docker-compose.test.yml run --rm tests
docker compose -f docker-compose.test.yml down -v
```

Locally against any Postgres: `TEST_DATABASE_URL=postgresql://... pytest`.
