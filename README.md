# Cert Master – Certificate Generation API System

Backend API for managing organisations, document templates, certificate/document issuance, human-readable document references and public QR verification.

## Tech Stack

- Django 6 + Django REST Framework
- PostgreSQL (required; no SQLite fallback)
- Gunicorn
- Docker (optional for Render or self-hosted Compose)
- Local filesystem storage or Supabase Storage
- SMTP or Resend for signup OTP emails

## Deployment Profiles

The same branch/image can run in two modes; only environment variables differ.

| Setting | Render deployment | Self-hosted server |
|---|---|---|
| Database | Render Postgres via `DATABASE_URL` | Compose Postgres via `POSTGRES_*` (or `DATABASE_URL`) |
| Storage | `STORAGE_BACKEND=supabase` | `STORAGE_BACKEND=local` |
| Static files | Supabase static bucket | nginx serves `data/static/` |
| Uploaded files | Supabase media bucket | `./data/media` on the server (not public; admin download endpoint) |
| HTTPS | Render proxy | nginx + TLS certificate |
| Cache | Postgres `DatabaseCache` | Postgres `DatabaseCache` |

Verification documents (KYC uploads) are always served through the authenticated admin-only endpoint:

```
GET /api/auth/admin/verification-documents/<id>/download/
```

`/media/` is not publicly served by nginx.

---

# Self-Hosted Production Deployment (Docker Compose + Postgres + host nginx)

## 1. Prepare the repository and directories

```bash
git clone <repo-url> /opt/cert-master
cd /opt/cert-master
git checkout production-hardening

cp .env.example .env
mkdir -p data/static data/media
sudo chown -R 1000:1000 data
```

The container runs as UID/GID `1000` (`appuser`); the bind-mounted `data/`
directories must be writable by that UID.

## 2. Configure `.env`

Edit `.env` and set at minimum:

- `SECRET_KEY` — generate a long random value:
  ```bash
  python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"
  ```
- `ALLOWED_HOSTS=api.example.com` (your exact API domain)
- `CERT_FRONTEND_URL`, `CORS_ALLOWED_ORIGINS`, `CSRF_TRUSTED_ORIGINS`
- `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` (do not reuse the
  example values; avoid `$` in the password or escape it)
- `STORAGE_BACKEND=local`
- Email settings (`EMAIL_PROVIDER=smtp` or `resend`, plus credentials/sender)

For a Postgres database outside Compose, set `DATABASE_URL` and
`DB_SSLMODE=require` instead of `POSTGRES_*`.

## 3. Start the stack

```bash
docker compose up -d --build
docker compose logs -f web
```

On startup the container entrypoint runs:

1. `python manage.py migrate --noinput`
2. `python manage.py createcachetable`
3. `python manage.py collectstatic --noinput`
4. Gunicorn bound to `0.0.0.0:8000`

Django is published only on `127.0.0.1:8000`; Postgres has no public port.

Check health:

```bash
curl -fsS http://127.0.0.1:8000/api/health/
```

## 4. Configure host nginx and HTTPS

Copy the template and replace the domain/certificate paths and repo path:

```bash
sudo cp deploy/nginx/cert-master.conf /etc/nginx/sites-available/cert-master
sudo editor /etc/nginx/sites-available/cert-master
sudo ln -s /etc/nginx/sites-available/cert-master /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

Use Certbot (or your certificate provider) for `api.example.com`:

```bash
sudo certbot --nginx -d api.example.com
```

The nginx template:
- redirects HTTP to HTTPS
- serves `/static/` from `/opt/cert-master/data/static/`
- blocks `/media/` (use the authenticated admin API instead)
- proxies `/api/` to `127.0.0.1:8000` with `X-Forwarded-Proto: https`

Ensure DNS for the domain points to this server and firewall allows ports
80/443 only (close 8000 and 5432 to the public internet).

## 5. Create an admin user

```bash
docker compose exec web python manage.py createsuperuser
```

Admin panel: `https://api.example.com/admin/`

## 6. Backups

Database:

```bash
docker compose exec -T db pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB" > backup.sql
```

Restore:

```bash
cat backup.sql | docker compose exec -T db psql -U "$POSTGRES_USER" "$POSTGRES_DB"
```

Also back up the `./data/media` directory (verification uploads).

---

# Render Deployment (existing profile)

`render.yaml` remains configured for Render:

- Postgres connection is injected from the Render database `cert-master-db`.
- Create two Supabase Storage buckets before deploying: `static` and `media`.
  `static` must be public so nginx-less Render can serve collected admin/static
  assets through Supabase public URLs. `media` stores verification uploads
  (served to admins only through the API).
- `STORAGE_BACKEND=supabase` with `SUPABASE_URL` / `SUPABASE_KEY` set in Render.
- `SUPABASE_KEY` must be the Supabase **service_role** key for server-side
  uploads/collectstatic (the anon key is subject to Storage RLS and will fail
  with `new row violates row-level security policy`). Keep this key server-side
  only. Alternatively, add explicit Storage RLS policies allowing the anon key
  to insert/select/update/delete in the `static` and `media` buckets.
- If your bucket names differ, set `SUPABASE_STATIC_BUCKET` and
  `SUPABASE_MEDIA_BUCKET` to the existing names.
- Set email variables in Render (`EMAIL_PROVIDER` plus SMTP or Resend values).
- Pre-deploy command runs migrate, create cache table and collectstatic.

`collectstatic` failing with `Bucket not found` means the configured static
bucket does not exist in the Supabase project (or the credentials point at a
different Supabase project).

If you deploy from the Render dashboard instead of the Blueprint, set the
same environment variables and Pre-Deploy Command manually.

## Switching / migrating from Render to the server

The code and API contract are identical in both environments.

1. Dump Render Postgres with `pg_dump` and restore into the server Postgres.
2. Copy verification files from Supabase into the server's `./data/media/verification_docs/`.
3. Set the server `.env` (`STORAGE_BACKEND=local`, server `ALLOWED_HOSTS`, database, email).
4. Start the server stack, point DNS at the server, configure nginx/TLS.
5. Update the frontend API base URL if the domain changed.

Uploaded files are stored under relative paths (`verification_docs/...`), so a
database restore plus copying those files preserves existing verification
document records.

---

# Local Development

```bash
cp .env.example .env
# For local development over plain HTTP, set at least:
#   DEBUG=true
#   STORAGE_BACKEND=local
#   POSTGRES_PASSWORD=authpass
mkdir -p data/static data/media
sudo chown -R 1000:1000 data
docker compose up --build
```

With `DEBUG=true` the console email backend is allowed (OTPs print to logs).
For production-like local testing set `DEBUG=false`, generate `SECRET_KEY`,
configure a real email provider, and set `LOCAL_HTTP=true` while testing over
`http://localhost:8000` (never set `LOCAL_HTTP` in real production).

## Tests

```bash
cd backend
python manage.py test
python manage.py check --deploy
```

Tests require a reachable PostgreSQL database. When running the test suite,
cache/throttling uses in-process `LocMemCache`; production uses Postgres-backed
`DatabaseCache` shared across workers.

---

# Security Behaviour

- `DEBUG=false` requires `SECRET_KEY`, explicit `ALLOWED_HOSTS`, and a real
  email backend; otherwise the app refuses to boot.
- HTTPS redirect, 1-year HSTS, secure cookies, CSRF on session writes and
  security headers are enabled by default in production.
- Session/CSRF cookies are `SameSite=None; Secure` because the SPA is hosted
  on a different origin (`https://oauther-fqj8.vercel.app`).
- Rate limits are keyed by account/email where possible and shared through
  `DatabaseCache`.
- Verification documents are private and downloadable only by staff/admin.
- Certificate field values are HTML-escaped before rendering.
- Active/issued documents are locked in the API and by PostgreSQL triggers.
- `SENTRY_DSN` optionally enables Sentry error tracking (PII disabled).

## API Docs

See `API_REFERENCE_GUIDE.md` and `postman-collection.json`.
