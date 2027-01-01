# Deployment & Live Hosting Guide (`tally-auto-poster`)

This directory contains production deployment templates for running **TallyPrime Auto-Poster** safely for an accounting/finance team.

---

## Security & Network Firewall Checklist

> **CRITICAL:** **Never expose, forward, publish, or proxy TallyPrime port `9000` to the public internet.** TallyPrime's HTTP XML gateway has no built-in TLS or authentication.

1. Keep TallyPrime port `9000` bound to `localhost` (or a physically/VLAN-segmented office LAN or private WireGuard/Tailscale VPN).
2. `src/tally_client.py` (`validate_tally_url`) enforces this in code: public IPs and non-allowlisted public domains raise `ValueError` before any HTTP request is made.
3. For Docker deployments, `docker-compose.yml` sets `TALLY_TRUSTED_HOSTS=host.docker.internal` and `TALLY_URL=http://host.docker.internal:9000`, and only binds Streamlit to `127.0.0.1:8501` behind Nginx HTTPS.
4. Restrict firewall rules on the TallyPrime host so port `9000` accepts connections **only** from `127.0.0.1` or the specific app server LAN IP.
5. Never commit `.env` or TLS private keys to source control.

---

## Option 1: Docker Compose (Streamlit + PostgreSQL)

1. Copy `.env.example` to `.env` and set strong `POSTGRES_PASSWORD` (and optional `TALLY_ADMIN_USER` / `TALLY_ADMIN_PASSWORD` or use the first-run UI setup form):
   ```bash
   cp .env.example .env
   ```
2. Build and start PostgreSQL + the Streamlit container (runs as non-root `appuser`):
   ```bash
   docker compose up -d --build
   ```
3. Configure Nginx using `deploy/nginx.conf` (install internal/ACME TLS certs at `/etc/nginx/certs/tally-poster.crt` and `.key`):
   ```bash
   sudo cp deploy/nginx.conf /etc/nginx/sites-available/tally-auto-poster.conf
   sudo ln -s /etc/nginx/sites-available/tally-auto-poster.conf /etc/nginx/sites-enabled/
   sudo nginx -t && sudo systemctl reload nginx
   ```
4. If migrating existing flat-file history (`data/audit/posted.json`, `audit.jsonl`, `errors.jsonl`) into PostgreSQL, sign in as `admin`, open **User Management**, and click **Run Legacy Migration** (or run `migrate_legacy_audit_dir("data/audit", Database.from_config())`).

---

## Option 2: Direct Linux Systemd + Nginx

1. Create service user and install into `/opt/tally-auto-poster`:
   ```bash
   sudo useradd --system --create-home --shell /usr/sbin/nologin tallyposter
   python3.12 -m venv /opt/tally-auto-poster/.venv
   /opt/tally-auto-poster/.venv/bin/pip install -r /opt/tally-auto-poster/requirements.txt
   ```
2. Optional local offline OCR packages (zero external API calls):
   ```bash
   sudo apt-get install -y tesseract-ocr poppler-utils
   ```
3. Create `/opt/tally-auto-poster/.env` from `.env.example` and lock permissions (`chmod 600 .env`).
4. Install and enable the systemd unit:
   ```bash
   sudo cp deploy/tally-auto-poster.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now tally-auto-poster
   ```
5. Front `127.0.0.1:8501` with `deploy/nginx.conf` for HTTPS termination and WebSocket proxying.

---

## Option 3: Windows On-Premise Host (Same Machine as TallyPrime)

1. Install Python 3.12 and dependencies (`pip install -r requirements.txt`).
2. Leave `DATABASE_URL` blank for embedded SQLite (`data/audit/tally_poster.db`), or point `DATABASE_URL` at a local/LAN PostgreSQL instance.
3. Keep `TALLY_URL=http://localhost:9000` and bind Streamlit to localhost (or use a local Caddy/Nginx TLS proxy or Tailscale VPN for remote accountants).
