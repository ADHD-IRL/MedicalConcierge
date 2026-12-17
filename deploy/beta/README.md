# Public beta hosting

This runs Conductor on one cloud server for a small group of beta testers.
Each tester gets **their own copy**: their own SQLite record, encryption key,
sign-in, backups and web address. One Caddy proxy is the only thing open to
the internet, and it gets HTTPS certificates from Let's Encrypt on its own.

```
internet ──443──▶ proxy (Caddy) ──▶ conductor-<id>   one container per tester,
                                    conductor-<id>   each with its own volume
                                    ...              and keys
```

This is a different setup from `deploy/README.md`, which keeps Conductor
private to your own devices. Both share the proxy's security settings
(`deploy/caddy/conductor-site.caddy`).

Before inviting anyone, decide whether testers enter real health data or
made-up data, and get the beta agreement in place. That decision is outside
this folder, but it comes first.

## Files

| File | What it is |
| --- | --- |
| `proxy.yml` | Caddy on ports 80 and 443, and the `conductor-beta` network |
| `Caddyfile` | The proxy's settings; loads every tester's site from `sites/` |
| `app.yml` | One tester's copy. Run once per tester, with its own project name |
| `add-tester.py` | Makes a tester's id, keys and proxy site |
| `offsite-backup.sh` | Nightly: copies every tester's encrypted backups off the server |
| `.env.example` | Your domain and email, for the proxy and `add-tester.py` |
| `app-shared.env.example` | The Anthropic key and settings every copy shares |

Made on the server and ignored by git: `.env`, `app-shared.env`,
`sites/*.caddy`, and `testers/` at the top of the repository (one folder of
keys per tester).

## Server setup (once)

1. **A Linux server** (Ubuntu 24.04, 2 vCPU, 4 GB RAM is plenty for 15
   testers) with disk encryption on if the provider offers it.
2. **SSH over Tailscale only, and only 80 and 443 open to the internet.**
   Install Tailscale on the server first, then from an SSH session *over
   the tailnet* (otherwise this cuts you off):

   ```bash
   ufw default deny incoming
   ufw allow in on tailscale0
   ufw allow 80,443/tcp
   ufw enable
   ```

   Docker publishes ports around ufw, so only publish what `proxy.yml` does.
3. **Automatic security updates:** `apt install unattended-upgrades`.
4. **Docker** and the Compose plugin, from Docker's own instructions.
5. **DNS:** a wildcard record `*.beta.yourdomain.com` pointing at the
   server's IP address.
6. **The code and settings:**

   ```bash
   git clone https://github.com/ADHD-IRL/MedicalConcierge.git /opt/conductor
   cd /opt/conductor
   cp deploy/beta/.env.example deploy/beta/.env                 # domain, email
   cp deploy/beta/app-shared.env.example deploy/beta/app-shared.env   # Anthropic key
   chmod 600 deploy/beta/app-shared.env
   ```

   Use an Anthropic key made for the beta, with a monthly spend limit.
7. **Start the proxy:** `docker compose -f deploy/beta/proxy.yml up -d`

## Adding a tester

```bash
cd /opt/conductor
python3 deploy/beta/add-tester.py
```

It prints the tester's id and address and the next commands:

1. **Copy both keys** (`testers/<id>/data_key` and `backup_key`) into your
   password manager, labelled with the id. Without `data_key` their record
   cannot be read, backups included.
2. **Start their copy:**
   `docker compose -p t-<id> -f deploy/beta/app.yml --env-file testers/<id>/env up -d --build`
3. **Load their address into the proxy:**
   `docker compose -f deploy/beta/proxy.yml exec proxy caddy reload --config /etc/caddy/Caddyfile`
4. **Get their one-time setup code** from the log (the command is printed),
   and send it and the address to the tester separately.

The first visit to a new address takes a few seconds while Caddy gets its
certificate. The setup code stops anyone else who finds the address from
creating the sign-in first.

Ids are random on purpose: every certificate's name is published in public
logs, so a tester's name in their address would be public too.

## Everyday commands

Every per-tester command takes the same three options; below, `T` stands for
`-p t-<id> -f deploy/beta/app.yml --env-file testers/<id>/env`.

| Task | Command |
| --- | --- |
| Is it up? | `docker compose T ps` |
| Logs | `docker compose T logs --tail 200 app` |
| Forgotten password | `docker compose T exec app python -m app.auth reset-password` |
| Take a backup now | `docker compose T exec app python -m app.backup now` |
| Backup status | `docker compose T exec app python -m app.backup status` |
| Update to the latest code | `git pull`, then `docker compose T up -d --build` for each tester |

Snapshot the server (your cloud provider's snapshot feature) before every
update. Each tester's data is in their volume and survives rebuilds.

## Off-server backups

Each copy backs itself up daily, encrypted with its `backup_key`, into its
own volume. `offsite-backup.sh` copies those files to storage elsewhere
with rclone; the instructions for the one-time rclone setup and the nightly
cron line are at the top of the script.

Test a restore once a month: copy one tester's newest `.mcbak` file to a
spare machine with the app installed and run
`python -m app.backup restore <file> <new folder>` with that tester's
`BACKUP_KEY`. Opening the restored record needs their `DATA_KEY` too.

## Removing a tester

This deletes their record for good. Do it when they leave the beta or ask
for their data to be deleted.

```bash
docker compose -p t-<id> -f deploy/beta/app.yml --env-file testers/<id>/env down -v
rm deploy/beta/sites/<id>.caddy
docker compose -f deploy/beta/proxy.yml exec proxy caddy reload --config /etc/caddy/Caddyfile
rm -r testers/<id>
```

Then delete their folder in the off-server storage and their keys from your
password manager. Without the keys, any copy you missed can't be read.

## Limits to tell testers about

- No two-factor sign-in, and no log of who viewed what.
- One sign-in per copy (family profiles work inside it).
- Every copy sits on one network behind the proxy. Copies can't read each
  other's files, but they could reach each other's sign-in page over that
  network; only code from this repository runs there.
- Document text and questions go to Anthropic; drug names go to RxNav
  (US National Library of Medicine).

## Troubleshooting

- **Certificate error on a new address:** the wildcard DNS record doesn't
  point at the server yet, or port 80 or 443 is closed. Check
  `docker compose -f deploy/beta/proxy.yml logs proxy`.
- **"502 Bad Gateway":** that tester's copy isn't running, or was started
  without `-p t-<id>`. Check `docker compose T ps`.
- **Saving fails with "Blocked: this request came from another site":** the
  address in the browser isn't `https://<id>.<BETA_DOMAIN>`.
- **Backups say "No BACKUP_KEY set":** `testers/<id>/backup_key` is missing
  or empty.
