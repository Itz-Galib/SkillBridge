# Google Cloud deployment

## Which deployment are you using?

- **Compute Engine VM:** use the committed `docker-compose.gcp.yml` and
  `deploy/Caddyfile`. Cloning/pulling this repository brings both files to the VM;
  no separate Compose upload is necessary.
- **Cloud Run:** does not run Docker Compose. Build the root `Dockerfile`, deploy
  that image, provide configuration through Cloud Run/Secret Manager, and connect
  persistent PostgreSQL. Do not use local SQLite or local file storage there.
  The Compose instructions below are specifically for a VM, not Cloud Run.

## Compute Engine prerequisites

Use a Linux VM with Docker Engine and the Docker Compose v2 plugin installed.
Allow sufficient memory for the Python dependencies, frontend build and OCR
(4 GB is a reasonable starting point; measure your workload).

1. Reserve a static external IP and point your domain's DNS A record at it.
   If an AAAA record exists, it must also reach this VM.
2. Allow inbound TCP **80 and 443** in the GCP VPC firewall and host firewall.
   Restrict SSH to your administration network. Do not expose API port 8000,
   nginx port 8080, or PostgreSQL port 5432 publicly.
3. Use external PostgreSQL: your existing Neon database or a securely connected
   Cloud SQL PostgreSQL instance. The VM must be able to reach it. Cloud SQL
   needs its own private networking or Auth Proxy setup; Compose does not
   provision a database, network, or Google Cloud resources.

This stack exposes Caddy directly to the internet. It terminates HTTPS and
automatically obtains/renews the certificate. Do not put another load balancer
or CDN in front without reviewing trusted proxy/client-IP configuration.
HTTPS is required for camera, microphone and screen-sharing on a public domain.

## Configure privately on the VM

```bash
git clone https://github.com/bappyBDN/SkillBridge.git
cd SkillBridge
cp .env.example .env
chmod 600 .env
nano .env
```

Set these values in the VM's **private** `.env` (examples below are placeholders):

```dotenv
APP_DOMAIN=skills.example.com
ENV=production
DATABASE_URL=postgresql://USER:PASSWORD@DB_HOST/DB_NAME?sslmode=require
SECRET_KEY=REPLACE_WITH_A_LONG_RANDOM_SECRET
STORAGE_BACKEND=database
SEED_DEMO=false
RETEST_COOLDOWN_HOURS=336
WEB_CONCURRENCY=1
```

Generate the signing key with `openssl rand -hex 32`. Keep it stable across
redeployments; rotating it invalidates existing session/passport signatures.
Configure AI provider keys in this same private file if hosted AI extraction is
wanted. Without provider keys, CV extraction uses the evidence-backed offline
parser. Configure SMTP before relying on email verification/reset delivery.

The production Compose file enforces production mode, disables demo-account
seeding, keeps CVs/photos in PostgreSQL, and derives the public app URL/CORS
origin from `APP_DOMAIN`. Do not include `https://`, a path or a trailing slash
in `APP_DOMAIN`.

Never commit `.env`, upload it as a build artifact, or paste expanded
`docker compose config` output into an issue: it contains runtime secrets.
The tracked `.env.example` contains placeholders only.

## Start and verify

```bash
docker compose -f docker-compose.gcp.yml config --quiet
docker compose -f docker-compose.gcp.yml up -d --build
docker compose -f docker-compose.gcp.yml ps
curl --fail https://skills.example.com/api/health
curl --fail https://skills.example.com/api/ready
```

Replace the example hostname with your domain. If certificates are not ready,
check DNS/firewall and `docker compose -f docker-compose.gcp.yml logs gateway`.
First builds can take several minutes.

Create an admin account interactively, then enroll MFA after signing in:

```bash
docker compose -f docker-compose.gcp.yml exec backend python create_admin.py
```

Test photo upload and a CV upload, review the extraction, save the profile, then
reload to verify persistence. Photos accept PNG/JPEG/WebP up to **2 MB**; CVs
accept PDF/DOCX/TXT/MD up to **5 MB**. Ingress allows 6 MB including multipart
overhead; backend file limits still apply. AI scores and monitoring alerts do
not bypass human review. Curated/synthetic question content remains MOCK.

## Deploy an update

Back up the database before updates that change schemas. On the VM:

```bash
git pull --ff-only origin main
docker compose -f docker-compose.gcp.yml config --quiet
docker compose -f docker-compose.gcp.yml up -d --build
curl --fail https://skills.example.com/api/ready
```

The existing private `.env` and named volumes remain in place. **Do not run
`docker compose down -v`**: it deletes named volumes, including certificate state
and any local files. PostgreSQL backups must be managed separately. Container
recreation during an update can briefly interrupt requests; this is a
single-VM setup, not a zero-downtime/high-availability deployment.
