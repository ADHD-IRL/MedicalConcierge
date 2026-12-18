# Deploying with Docker Compose

This runs Medical Concierge the way `docs/ARCHITECTURE.md` section 7
recommends: **self-hosted, reachable only from your own devices, never the
public internet.**

Think of it as a house with no street door. Tailscale is a private hallway
that only your phones and laptops can walk down, and Caddy is the lock on
the one door off that hallway: it checks the HTTPS certificate, adds the
security headers, and hands the request to the app.

## Stack

- `app`: the FastAPI backend (`backend/Dockerfile`).
- `tailscale`: joins your tailnet as its own device (for example `homebox`).
- `proxy`: Caddy (`deploy/Caddyfile`), living inside the `tailscale`
  container's network. It serves HTTPS with a certificate Tailscale issues
  for your MagicDNS name, so browsers trust it with no extra steps.

Nothing is published on the host's own ports, so even a VPS with an open
firewall has nothing to find.

**Hosting a public beta for other people instead?** That is a different
setup, one copy per tester behind a public HTTPS proxy: see
`deploy/beta/README.md`. A `lan` profile (below) replaces the last two
for a home network without Tailscale.

## One-time Tailscale setup

In the Tailscale admin console (login.tailscale.com):

1. **DNS:** turn on **MagicDNS**, then **HTTPS Certificates**. Note your
   tailnet name, something like `tail1234.ts.net`.
2. **Settings > Keys:** generate an auth key. One-off (not reusable) is
   best; tick **Pre-approved** if device approval is on. Copy it once.

Certificate names are published in public certificate logs, so pick a bland
device name (the default is `homebox`).

## Setup

On the host (home server, NAS or VPS) with Docker and the Compose plugin:

```bash
# App settings
echo "ANTHROPIC_API_KEY=sk-ant-your-key-here" > backend/.env

# Hosting settings
cp .env.example .env
#   edit .env:
#     MC_DOMAIN=homebox.tail1234.ts.net   (your device + tailnet name)
#     TS_AUTHKEY=tskey-auth-...           (from step 2)

# Database key and password. Compose reads both of these as files, so they
# have to exist before the stack will start. See docs/DATABASE.md.
python3 deploy/make-secrets.py

docker compose up -d --build
docker compose ps        # db, app, tailscale and proxy should all say healthy
```

Then, from any device signed in to your tailnet, open
`https://homebox.tail1234.ts.net`. The first load can take a few seconds
while Tailscale issues the certificate.

Once `homebox` shows in your Tailscale machine list, **delete the
`TS_AUTHKEY` value from `.env`**. The login is kept in the
`tailscale-state` volume and the key is no longer needed.

Then back up `secrets/data_key` somewhere separate from this machine, such as
a password manager. Without it the record cannot be read, backups included.
`docs/DATABASE.md` covers the key and how to change it.

## Lock it to your own devices (recommended)

By default every device on your tailnet can reach every other. If you share
the tailnet with family, or add servers later, limit who can reach the app.
Put `TS_EXTRA_ARGS=--advertise-tags=tag:medconcierge` in `.env` (create the
auth key with that tag too), then in the admin console's **Access controls**:

```json
{
  "tagOwners": { "tag:medconcierge": ["autogroup:admin"] },
  "acls": [
    { "action": "accept", "src": ["autogroup:member"], "dst": ["tag:medconcierge:443,80"] }
  ]
}
```

Replace `autogroup:member` with your own login (for example
`you@example.com`) to make it yours alone, and merge this into your
existing policy rather than replacing it. Leave **Funnel** off for this
device: Funnel would put it on the public internet.

## First visit: create the sign-in

The first time you open the app it asks you to create the household sign-in
(a username and a password of at least 10 characters). Because you're doing
this from another device, it also asks for a **setup code**, which the app
prints in its log until the sign-in exists:

```bash
docker compose logs app | grep "setup code"
```

The code stops anyone else on the network from creating the account before
you do. After that, every browser has to sign in, and stays signed in for 14
days (`SESSION_DAYS` in `backend/.env`).

**Forgot the password?** On the host:

```bash
docker compose exec app python -m app.auth reset-password
```

That signs every browser out; your records are untouched.

## Where to run it

**Home server or always-on PC (first choice).** Your data stays in your
house. Turn on disk encryption (BitLocker on Windows, LUKS or an encrypted
dataset on Linux or a NAS) and stop the machine from sleeping.
On Windows, use Docker Desktop with the WSL 2 engine.
On a NAS without `/dev/net/tun` (some Synology models), remove the
`devices:` and `cap_add:` lines from the `tailscale` service and set
`TS_USERSPACE=true` in `.env`.

**Small VPS (if you'd rather not run hardware).** Same steps. Also:

- Put Docker's data on an encrypted volume, since most VPS disks aren't
  encrypted by default, and keep encrypted backups off the box.
- Install Tailscale on the VPS itself too, then allow SSH only over the
  tailnet and close everything else, for example
  `ufw default deny incoming && ufw allow in on tailscale0 && ufw enable`.
  Run that from an SSH session over the tailnet, or it cuts off your own
  connection. This stack publishes no ports, so the usual
  Docker-bypasses-ufw problem doesn't apply to it.
- Turn on automatic security updates for the OS.

## Without Tailscale: the `lan` profile

For a home network only. In `.env` set `COMPOSE_PROFILES=lan`,
`MC_DOMAIN` to the name or IP you'll type (for example `192.168.1.20`), and
`MC_LAN_BIND` to the host's LAN IP. `MC_LAN_BIND` defaults to `127.0.0.1`,
meaning this computer only. **Never set it to a public IP.** Caddy then signs
its own certificate, which each device has to trust once:

```bash
docker compose exec proxy-lan cat /data/caddy/pki/authorities/local/root.crt
```

Import that file into the OS or browser trust store on each device.

## What the proxy adds

HTTPS with HTTP redirected to it, HSTS, a Content Security Policy that only
allows this site, no framing, no referrer, no caching of any page (health
data shouldn't sit in a browser cache), a 32 MB upload limit, and no
`Server` header. The app's pages use inline scripts, so the policy has to
allow `'unsafe-inline'` for now; moving those scripts into files would let
it be removed. The panel's live progress stream is left uncompressed so it
arrives as it happens.

## Backups

The record lives in Postgres, and every health value in it is sealed with
the key in `secrets/data_key`:

```bash
docker compose exec db pg_dump -U medconcierge -Fc medconcierge > medconcierge.dump
```

The dump holds only sealed values, but keep it on storage you control.
**Restoring needs the dump and the key**, so back `secrets/data_key` up
separately and never in the same place as the dump. `docs/DATABASE.md`
covers the key, changing it, and moving an existing record in.

This is the only backup here. The app also has one of its own
(`BACKUP_KEY`, `python -m app.backup`), which copies the SQLite file and so
does not apply to this deployment: it refuses and points back here rather
than writing a backup of the file left behind by the move to Postgres.
`python -m app.backup restore` still works, for reading an old backup from
before the move; bring that file in with `python -m app.storage migrate`.

## Updating

```bash
git pull
docker compose build
docker compose up -d
```

The named volume is untouched by rebuilds, so your data persists across
updates.


## Moving to a HIPAA-eligible host later

HIPAA covers healthcare providers, insurers and the businesses that handle
records for them. Running this for your own household isn't covered. It
starts to matter once you hold other people's records as a service, so
check with a HIPAA attorney before you do. What would change then:

- **Host:** a cloud that signs a Business Associate Agreement (BAA), such as
  AWS, Google Cloud or Azure, using only the services it lists as eligible.
  Most budget VPS providers don't sign BAAs.
- **Every vendor that touches the data needs a BAA,** including the LLM API
  (ask Anthropic about a BAA and zero data retention). Ask whether Tailscale
  will sign one, or use the cloud's own private networking or VPN instead.
- **People, not a household:** a sign-in per person with multi-factor, and
  an audit log of who viewed or changed each record. Neither exists yet.
- **Encryption at rest with managed keys** for the database, files and
  backups, plus a written risk assessment and policies.
- **The proxy carries over.** For a public address with a real domain,
  remove the `import tls_...` line from the Caddyfile and Caddy fetches
  Let's Encrypt certificates on its own, or put it behind the cloud's load
  balancer.

## Troubleshooting

- **`proxy` stays at "Created":** it waits for Tailscale to be up. Run
  `docker compose logs tailscale`; usually the auth key is missing, used or
  expired. Make a new one, put it in `.env`, and run `docker compose up -d`.
- **Caddy log says "server block without any key is global configuration":**
  `MC_DOMAIN` is empty in `.env`.
- **Browser shows a certificate error on the tailnet:** HTTPS Certificates
  isn't turned on in the admin console, or `MC_DOMAIN` doesn't match the
  device's full MagicDNS name.
- **Saving fails with "Blocked: this request came from another site":** the
  address in the browser doesn't match `MC_DOMAIN`. If you use another name
  on purpose, add it to `backend/.env`, for example
  `TRUSTED_ORIGINS=https://other-name.tail1234.ts.net`.
- **App stopped answering after Tailscale restarted:** the proxy notices
  within about a minute and restarts itself (`deploy/proxy-run.sh`). If you
  can't wait, run `docker compose restart proxy`.
- **Caddyfile changes:** the security headers and proxy settings live in
  `deploy/caddy/conductor-site.caddy`, shared with the beta setup. The
  admin API is off, so apply changes with `docker compose restart proxy`.
