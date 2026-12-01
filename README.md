# Financial Help Desk & Fund Requisition System

A Django web application for submitting, reviewing, disbursing, and reconciling organizational fund requests. It includes a role-based dashboard, a multi-stage approval workflow, an authenticated REST API, and an append-only application audit history.

## Workflow

1. **Employee** creates a draft for the planned activity, adds the justification and amount, and submits it.
2. **Supervisor** reviews departmental need and activity fit.
3. **M&E Officer** checks the request against indicators and compliance standards.
4. **Program Lead** reviews program alignment and implementation readiness.
5. **Executive Director** provides final executive approval (and can approve, request revision, or reject).
6. **Finance** reviews the request, creates the voucher, selects bank transfer or petty cash, and records disbursement.
   Administrative activities are the only exception: submission or resubmission routes directly to Finance; all non-administrative requests must pass through each preceding approval stage.
7. **Requester** submits actual spend, an activity report, and receipt or invoice evidence. Any unspent balance is calculated for reconciliation.
8. **Internal Audit** validates the accountability evidence before closing the request. The final request status is **Completed**.

At any approval stage, an approver can request a revision or reject the request. Revision comments and every status transition are recorded in the request history. Final accountability reconciles the approved amount to actual spending.

## Features

- Role-aware dashboard and approval queue for employees, supervisors, M&E, program leads, executive directors, finance staff, Internal Audit, and administrators.
- Server-enforced status transitions, department-scoped supervisor approvals, and date-limited delegation.
- Accountability reports and receipt/invoice uploads, limited to PDF and common image formats, up to 15 MB per file.
- Read-only audit history and protected, authenticated file downloads.
- Internal Audit-only monthly, quarterly, and annual requisition reports with CSV export.
- Django admin for user account and workflow setup.
- REST API under `/api/` using Django session or HTTP Basic authentication.

## Requirements

- Python 3.10+ and SQLite (included with Python) or PostgreSQL for native local development, **or**
- Docker Engine / Docker Desktop with Docker Compose v2 (`docker compose`) for containerized local execution

## Local setup

```bash
git clone https://github.com/CUSTOMIZE-137/financial-help-desk-and-fund-requisition-system.git
cd financial-help-desk-and-fund-requisition-system
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py createsuperuser
python manage.py runserver
```

By default, the app uses SQLite at `db.sqlite3` and local development settings. Sign in at `http://127.0.0.1:8000/admin/` with the superuser, then create staff accounts. Set each account's role and department in the admin before testing the workflow. The dashboard is at `http://127.0.0.1:8000/`.

To configure environment variables, copy `.env.example` to `.env` and export its values in your shell. For PostgreSQL, set `DATABASE_URL` (or `POSTGRES_URL`) or set `DB_ENGINE=django.db.backends.postgresql` and provide `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, and `DB_PORT`. Set a unique `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=False`, and production `DJANGO_ALLOWED_HOSTS` before deployment. Do not use the example secret outside local development.

## Running locally with Docker

The repository includes a production-ready `Dockerfile` (Python 3.12, Gunicorn, WhiteNoise with pre-built `ManifestStaticFilesStorage` assets, non-root `appuser`, and `/healthz/` liveness checks) and a multi-service `docker-compose.yml` (`db` PostgreSQL 16, `redis` Redis 7, `web`, and `worker`).

### Option 1: Full stack with Docker Compose (recommended)

This mirrors the full production architecture locally (PostgreSQL, Redis cache/sessions, Gunicorn + WhiteNoise, shared media volume, and the durable background task worker):

1. **Build and start all services** (works out of the box without editing `.env`):
   ```bash
   docker compose up --build -d
   ```
   On startup, `web` automatically runs `python manage.py migrate --noinput` before launching Gunicorn, and `worker` waits until `web` passes its health check before polling the task queue.

2. **Verify service health**:
   ```bash
   docker compose ps
   curl http://localhost:8001/healthz/
   curl http://localhost:8001/readyz/
   ```

3. **Create an administrator account**:
   ```bash
   docker compose exec web python manage.py createsuperuser
   ```
   Then open `http://localhost:8001/` (or `http://localhost:8001/admin/`). You can enroll additional staff via `/users/enroll/` or `docker compose exec web python manage.py enroll_users ...`.

4. **Useful Docker Compose commands**:
   ```bash
   # Follow web and worker logs
   docker compose logs -f web worker

   # Run Django system checks inside the container
   docker compose exec web python manage.py check

   # Stop containers (keeps database and uploaded media volumes)
   docker compose down

   # Stop containers and wipe local database + media volumes
   docker compose down -v
   ```

> **Note on local HTTP cookies and host port:** `docker-compose.yml` binds the host loopback port to `8001` by default (`127.0.0.1:8001 -> 8000`) so it does not collide with another system using port `8000`, and sets `SESSION_COOKIE_SECURE=False`, `CSRF_COOKIE_SECURE=False`, and `SECURE_HSTS_SECONDS=0` so sign-in and CSRF work over plain `http://localhost:8001` locally even with `DJANGO_DEBUG=False`. To choose a different host port, set `APP_PORT` (for example `APP_PORT=8002 docker compose up --build -d` or in `.env`) — `CSRF_TRUSTED_ORIGINS` and `SITE_URL` automatically follow `APP_PORT` unless explicitly overridden.

### Option 2: Standalone container (`Dockerfile` only)

To build and test the web image by itself (for example with local SQLite or an external PostgreSQL database):

```bash
docker build -t financial-helpdesk:local .
docker run --rm -p 127.0.0.1:8000:8000 \
  -e DJANGO_DEBUG=True \
  -e DJANGO_SECRET_KEY=local-dev-secret \
  -e DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1 \
  financial-helpdesk:local
```

When running standalone with a fresh database, apply migrations first (e.g. `docker run --rm ... financial-helpdesk:local python manage.py migrate --noinput`).

### Preparing for AWS EC2 deployment with a `Caddyfile` (two independent systems)

The `Dockerfile` and `docker-compose.yml` are structured so this stack can sit behind a shared **Caddy** reverse proxy on a single AWS EC2 instance alongside a second independent application:

- **Loopback-only port binding & configurable port**: `web` binds to `${APP_BIND_IP:-127.0.0.1}:${APP_PORT:-8001}:8000`, so Gunicorn is never exposed directly to the public internet and will not clash with a co-hosted system on port `8000` (e.g., `127.0.0.1:8000` for the first system and `127.0.0.1:8001` for FinanceDesk).
- **Strict service isolation**: `db` and `redis` live solely on this project's private `internal` Docker network (`name: financial-helpdesk`), keeping them unreachable from the second system.
- **Reverse-proxy & TLS readiness**: Gunicorn trusts forwarded headers via `GUNICORN_FORWARDED_ALLOW_IPS` (default `*`), Django honors `X-Forwarded-Proto: https`, `Caddyfile` is excluded from `.dockerignore`, and the container `HEALTHCHECK` automatically uses the first host in `DJANGO_ALLOWED_HOSTS` so custom domains never fail liveness checks.
- **Production `.env` values behind Caddy HTTPS**:
  ```dotenv
  DJANGO_DEBUG=False
  DJANGO_SECRET_KEY=<generate-a-strong-random-key>
  POSTGRES_PASSWORD=<generate-a-strong-db-password>
  APP_BIND_IP=127.0.0.1
  APP_PORT=8001
  DJANGO_ALLOWED_HOSTS=finance.mukisafoundation.org
  CSRF_TRUSTED_ORIGINS=https://finance.mukisafoundation.org
  SITE_URL=https://finance.mukisafoundation.org
  CANONICAL_SITE_URL=https://finance.mukisafoundation.org
  SESSION_COOKIE_SECURE=True
  CSRF_COOKIE_SECURE=True
  SECURE_HSTS_SECONDS=31536000
  SECURE_SSL_REDIRECT=False
  LOGIN_TRUSTED_PROXY_COUNT=1
  GUNICORN_WORKERS=2
  ```
  Keep `SECURE_SSL_REDIRECT=False` because Caddy handles HTTP-to-HTTPS redirection and automatic TLS certificates.
- **Routing with the included `Caddyfile` (reverse proxy)**:
  A reverse-proxy [`Caddyfile`](Caddyfile) configured solely for FinanceDesk (`finance.mukisafoundation.org`, `20MB` upload limit for 15 MB receipt/invoice files, and `/healthz/` active health checks with `Host` and `X-Forwarded-Proto` headers) is included at the repository root (and excluded from the app image via `.dockerignore`). Caddy automatically handles HTTPS certificates, preserves the `Host` header, and forwards `X-Forwarded-Proto` and `X-Forwarded-For` to Gunicorn.
  - **EC2 host-installed Caddy (systemd)**: copy, link, or `import` this `Caddyfile` into your host `/etc/caddy/Caddyfile` alongside your second system's site block (override `FINANCEDESK_DOMAIN` / `FINANCEDESK_UPSTREAM` if needed; defaults to `127.0.0.1:8001`).
  - **Containerized Caddy in Docker**: create a shared external network (`docker network create caddy_net`), set `FINANCEDESK_UPSTREAM=financedesk-web:8000`, and attach only `web` to `caddy_net` via a Compose override file (for example `docker-compose.caddy.yml`, which is already ignored by `.dockerignore`):
    ```yaml
    services:
      web:
        ports: !reset []
        networks:
          internal:
          caddy_net:
            aliases:
              - financedesk-web

    networks:
      caddy_net:
        external: true
    ```
    Start with `docker compose -f docker-compose.yml -f docker-compose.caddy.yml up -d --build`. Each system's `db` and `redis` stay strictly on their own private `internal` network.

## Deploying on Vercel

The repository includes `vercel.json` and `build_files.sh` for serverless deployment on Vercel:

1. **Import the repository** into Vercel.
2. **Configure Environment Variables** in your Vercel Project Settings:
   - `DJANGO_SECRET_KEY` — a strong random secret key.
   - `DJANGO_DEBUG` — `False` (defaults to `False` automatically when `VERCEL=1`).
   - `DATABASE_URL` or `POSTGRES_URL` — your managed PostgreSQL connection string (e.g., Vercel Postgres / Neon or Supabase pooler URL), or `DB_ENGINE`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`.
   - `AWS_STORAGE_BUCKET_NAME`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and optionally `AWS_S3_ENDPOINT_URL` / `AWS_S3_REGION_NAME` — S3-compatible object storage (e.g., AWS S3, Cloudflare R2, or Supabase Storage) for receipt, invoice, and attachment uploads.
   - `RUN_MIGRATIONS_ON_BUILD` — set to `true` to run `python manage.py migrate --noinput` automatically during Vercel builds.
3. **Deploy**: Vercel will execute `build_files.sh` to collect static assets into `staticfiles_build/static` and serve the Django WSGI application via `financial_helpdesk/wsgi.py`.

### Preview / Staging Environment (Pre-Production)

Per [Vercel's Preview Environment (Pre-Production) documentation](https://vercel.com/docs/deployments/environments#preview-environment-pre-production), any push to a non-production Git branch (such as `staging`) or pull request automatically deploys to the **Preview** environment (`VERCEL_ENV=preview`):

1. **Git Branch Setup (`staging`)**:
   - `main` is the **Production** branch.
   - `staging` (and any feature/PR branch) triggers a **Preview** deployment with a branch alias (`https://<project>-git-staging-<scope>.vercel.app`) as well as a unique commit URL (`VERCEL_URL`).
   - `financial_helpdesk/settings.py` automatically trusts `VERCEL_URL`, `VERCEL_BRANCH_URL`, and `VERCEL_PROJECT_PRODUCTION_URL` in `ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS`, sets `SITE_URL` to the preview branch URL when not overridden, isolates S3 uploads under `preview/media/` by default, and disables `SECURE_HSTS_PRELOAD` on preview domains.

2. **Preview-Scoped Environment Variables**:
   In **Vercel Dashboard → Project Settings → Environment Variables**, add variables scoped to **Preview** (and optionally restricted to the `staging` Git branch):
   - `DATABASE_URL` / `DATABASE_URL_UNPOOLED` — connection strings for your isolated Neon `staging` branch (`neon.ts` keeps `staging` and `preview` branches persistent while expiring ephemeral feature branches after 7 days).
   - `DJANGO_SECRET_KEY` — a separate secret key for pre-production.
   - `WORKFLOW_EMAIL_NOTIFICATIONS` — `False` (or point `EMAIL_HOST` to a sandbox SMTP sink such as Mailpit/Mailtrap so staging tests do not email real staff).

3. **Custom Staging Domain (Optional)**:
   In **Vercel Dashboard → Project Settings → Domains** (or **Environments**), assign a pre-production domain (e.g., `staging.financedesk.example.org`) and link it to the `staging` Git branch, then add that hostname to `DJANGO_ALLOWED_HOSTS` and `https://staging.financedesk.example.org` to `CSRF_TRUSTED_ORIGINS` for the Preview environment.

## Enrolling Users on Deployment

Administrators can enroll staff accounts with cryptographically generated temporary credentials, send invitation emails, and enforce a mandatory password change on first sign-in using either the **Admin Enrollment Web Interface** or the **CLI Management Script**:

1. **Admin Enrollment Web Interface (`/users/enroll/`)**:
   - Sign in as a superuser or `ADMIN` user and open **User enrollment** in the navigation bar (`/users/enroll/`).
   - Enroll individual users or upload a bulk CSV roster (`username,email,first_name,last_name,role,department`).
   - Re-issue temporary passwords and resend invitations for existing accounts at any time.

2. **CLI Management Command (`enroll_users`)**:
   ```bash
   # Enroll a single staff member and send an email invitation
   python manage.py enroll_users --username jdoe --email jdoe@example.org --first-name Jane --last-name Doe --role SUPERVISOR --department Programs

   # Bulk-enroll staff from a CSV file and export generated temporary credentials
   python manage.py enroll_users --csv staff.csv --output-credentials credentials.csv
   ```

3. **First-Login Password Reset Enforcement**:
   - Accounts enrolled with temporary credentials have `must_change_password=True`.
   - Upon first sign-in, the user is redirected to `/password-change/` (and blocked from all other web pages and API endpoints) until they set a distinct personal password.

## Production Growth & Operational Architecture

- **PostgreSQL & Connection Pooling**: Configure via `DATABASE_URL=postgresql://user:pass@host:5432/dbname` or `DB_*` variables with persistent connection reuse (`DB_CONN_MAX_AGE=60`), automatic connection health checks (`DB_CONN_HEALTH_CHECKS=True`), and SSL options (`DB_SSLMODE`).
- **Shared & S3-Compatible Object Storage**: Set `STORAGE_BACKEND=shared_fs` for multi-worker POSIX/NFS/EFS volumes or `STORAGE_BACKEND=s3` (with `AWS_STORAGE_BUCKET_NAME`, `AWS_S3_REGION_NAME`, `AWS_S3_ENDPOINT_URL`) for AWS S3, MinIO, Cloudflare R2, or DigitalOcean Spaces with private objects and presigned URLs.
- **Query Optimization & Indexing**: Composite database indexes on `Requisition`, `RequisitionLog`, `User`, and `BackgroundTask`, single-query `aggregate()` dashboard counters, `select_related`/`prefetch_related` preloading, and `bulk_create` line-item persistence.
- **Caching**: Redis cache support via `REDIS_URL` (falling back to `LocMemCache` locally) with signal-driven cache version invalidation for delegation lookups, dashboard counts, and generated requisition PDFs.
- **Background Processing (`run_worker`)**: Durable `BackgroundTask` queue supporting `BACKGROUND_TASK_MODE=db_queue|thread|eager` for asynchronous enrollment invitations, workflow notifications, and PDF cache pre-warming with exponential backoff retries (`python manage.py run_worker`).
- **Operational Infrastructure**: Liveness (`/healthz/`) and readiness (`/readyz/`) probes, structured logging, reverse-proxy TLS/HSTS headers, and multi-service `Dockerfile` + `docker-compose.yml` (`db`, `redis`, `web`, `worker`).

## Tests and checks

```bash
python manage.py check
python manage.py test
```

## Main web routes

- `/` — dashboard
- `/users/enroll/` — administrator user enrollment, CSV import, and invitation management
- `/password-change/` — first-login and account password reset
- `/approval-queue/` — actions available to the signed-in user
- `/reports/internal-audit/` — Internal Audit reporting and CSV export
- `/requisitions/new/` — create a draft
- `/requisitions/<id>/` — request details and audit history
- `/requisitions/<id>/accountability/` — submit liquidation documents
- `/admin/` — administrative setup

## REST API

- `POST /api/auth/login/`, `POST /api/auth/logout/`, and `POST /api/auth/password-change/`
- `GET, POST /api/requisitions/`
- `GET, PUT, PATCH /api/requisitions/<id>/`
- `POST /api/requisitions/<id>/transition/` with `action` and optional `comments`
- `GET /api/requisition-logs/`
- `GET, POST /api/accountability/`
- `GET, POST /api/attachments/`
- `GET /api/files/<kind>/<id>/` for authenticated protected downloads
- `GET, POST /api/users/` (administrator only)

Session-authenticated browser/API requests must include Django's CSRF token for unsafe methods. HTTP Basic authentication is available for API clients and should only be used over TLS outside local development.
