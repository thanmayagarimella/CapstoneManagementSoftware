# Deployment

The repository includes a Docker image and a local Docker Compose stack for PostgreSQL, Gunicorn, and Nginx. The Compose stack is a reviewable deployment baseline; it does not provision a public host, certificates, DNS, or managed database.

## Local Compose run

1. Copy `.env.example` to `.env` and replace the Django and PostgreSQL placeholders. Generate a key with `python -c "import secrets; print(secrets.token_urlsafe(64))"`. Keep `.env` out of version control.
2. Start the stack with `docker compose up --build -d`.
3. Open `http://localhost:8080/`. `web` runs migrations and `collectstatic` at startup. `/healthz/` returns `ok` when Django can reach PostgreSQL.
4. Create a platform admin with `docker compose exec web python manage.py createsuperuser`.
5. To populate fictional sample data, run `docker compose exec web python manage.py seed_demo`. Demo role buttons stay disabled unless `DEMO_LOGIN_ENABLED=true` is explicitly set.

The app is reachable through Nginx at port 8080; PostgreSQL is published only on loopback port 5433 for local maintenance tools. Uploaded files are bind-mounted at `PRIVATE_UPLOAD_ROOT` and are not exposed by Nginx. Static files, including the vendored HTMX library, use a separate read-only Nginx mount.

## Production checklist

- Build the Docker image from a reviewed commit and run it as the supplied unprivileged `app` user.
- Use PostgreSQL reachable only from the app network. Set `DJANGO_DEBUG=false`, a private random `DJANGO_SECRET_KEY`, exact `DJANGO_ALLOWED_HOSTS`, and the public HTTPS origin in `DJANGO_CSRF_TRUSTED_ORIGINS`.
- Terminate TLS at Nginx or a trusted reverse proxy. Set `DJANGO_SECURE_SSL_REDIRECT=true`, `DJANGO_SESSION_COOKIE_SECURE=true`, `DJANGO_CSRF_COOKIE_SECURE=true`, and a deliberate HSTS duration after HTTPS is verified. Enable `DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS` and `DJANGO_SECURE_HSTS_PRELOAD` only when those policies fit every affected hostname.
- If Django is behind a proxy, only trust `X-Forwarded-Proto` when that proxy removes client-supplied copies and writes the value itself. The included Nginx sample writes the header from its connection scheme.
- The login endpoint permits 10 failed attempts per source IP in 15 minutes, then blocks that IP for 15 minutes. It stores only a secret-keyed digest of the address and prunes stale entries during later sign-in requests. `LOGIN_RATE_LIMIT_TRUST_X_REAL_IP=true` is set in Compose because its Nginx overwrites `X-Real-IP`; enable it elsewhere only when the trusted proxy does the same.
- Keep `DEMO_LOGIN_ENABLED=false` outside an intentionally public demo environment. The demo endpoint can sign in as any active coordinator, guide, or student in the single flagged demo university.
- Configure SMTP with the `DJANGO_EMAIL_BACKEND`, `EMAIL_*`, and `DEFAULT_FROM_EMAIL` variables. Use a real sender and protect SMTP credentials.
- Keep private uploads on durable storage outside the static web root, preserve restrictive file permissions, and allow downloads only through Django's permission-checked view.
- Persist `staticfiles` for the reverse proxy or use an equivalent static-file service. Never route private uploads through a public static or media alias.
- Run `python manage.py check --deploy` with production environment variables and review every reported warning before release. HSTS subdomain and preload warnings are expected while those opt-in settings remain off. Review logs, database access, resource limits, backups, and restore readiness.

This repository's Compose stack is intentionally HTTP-only for local use. Production HTTPS configuration and infrastructure-specific monitoring, secret management, and database provisioning must be supplied by the deployment environment.
