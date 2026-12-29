# Capstone project management

A Django application for a university's final-year capstone cycle. It keeps team formation, topic decisions, milestone submissions, reviews, marks, and the team's next action in one place.

## Screenshots

The screenshots show the app's rendered templates with fictional demo data.

### Coordinator dashboard

![Coordinator dashboard](docs/screenshots/coordinator-dashboard.png)

### Guide dashboard

![Guide dashboard](docs/screenshots/guide-dashboard.png)

### Student dashboard

![Student dashboard](docs/screenshots/student-dashboard.png)

## Stack

- Django 5.2 LTS, server-rendered templates, and locally served HTMX dashboard filtering
- PostgreSQL for deployments; SQLite is available for the automated test suite
- Python 3.13 (the supplied Docker image uses this version)
- Gunicorn and Nginx for the supplied container baseline

## Local setup

For a separate temporary demo, [deploy the free-demo branch on Render](https://render.com/deploy?repo=https://github.com/thanmayagarimella/CapstoneManagementSoftware/tree/free-demo). Check that both resources show the free plan before applying. Open the service's Environment tab and use the generated `DEMO_ACCESS_PASSWORD` with any of these fictional accounts:

- Coordinator — `coordinator@demo.capstone.test`
- Guide — `guide.one@demo.capstone.test`
- Student — `student.01@demo.capstone.test`

Use test data only. The free database expires after 30 days and uploads are temporary. In this preview, create a link and choose **Open email draft** to send it through your mail app. Automatic SMTP delivery is disabled on this host.

### Run locally

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
$env:DJANGO_DEBUG = "true"
$env:DJANGO_SECRET_KEY = "local-development-only"
$env:POSTGRES_DB = "capstone"
$env:POSTGRES_USER = "capstone"
$env:POSTGRES_PASSWORD = "local-password"
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

University registration creates a pending coordinator account. A platform admin approves the university before that coordinator can sign in. Coordinators manage only their assigned departments.

Run the test suite with `$env:DJANGO_TEST_SQLITE = "true"; pytest`. PostgreSQL uses `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, and `POSTGRES_PORT`. In non-debug mode, `DJANGO_SECRET_KEY` is required. SQLite mode is intended for tests only.

## Invitation email

Coordinators can create manual links or send individual and Excel invitations from Invitations.
The web process and the delivery worker must share the database and environment.

1. Set `INVITE_BASE_URL` to the public HTTPS address of this app. Add its hostname to `DJANGO_ALLOWED_HOSTS`. Links on localhost only work on the same computer.
2. For the application sender, set `DJANGO_EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend`, `DEFAULT_FROM_EMAIL`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS`, `EMAIL_HOST_USER` and `EMAIL_HOST_PASSWORD`.
3. To allow university SMTP settings, generate a Fernet key once with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` and store it securely as `INVITE_EMAIL_KEY`. Keep the same key across restarts. If it is lost, coordinators must re-enter their SMTP credentials. Add trusted university SMTP hostnames to `INVITE_SMTP_HOSTS` as a comma-separated list. Gmail and Microsoft 365 are listed by default. Provider accounts must allow SMTP password or app-password authentication. OAuth-only accounts require a compatible relay.
4. Apply migrations. Compose starts the invitations worker. For a manual deployment run `python manage.py send_invitations --watch` alongside the app. A single run without `--watch` drains pending messages.

Email settings are shared by coordinators at the same university. Queued emails use the sender configured at delivery time. Invitation history shows whether the SMTP server accepted each message. Replacing an invitation invalidates its previous link.

## Demo data

The fictional demo university can be created or refreshed with:

```powershell
python manage.py seed_demo
```

The seed includes three role accounts, two batches, sample teams, topic decisions, and a private sample submission. Demo users have unusable passwords. To enable the one-click coordinator, guide, and student buttons, set `DEMO_LOGIN_ENABLED=true` only in the demo environment. It is false by default.

## Operations

- [Deployment](docs/deployment.md): local Docker Compose and production configuration
- [Backups and restore](docs/backups.md): PostgreSQL and private uploads

For an isolated Compose run, copy `.env.example` to `.env`, generate a fresh secret key, replace the database password, then use `docker compose up --build -d`. Open `http://localhost:8080/`.

## Capstone workflow

- Coordinators import student and guide rosters from CSV, manage teams, guide assignments, milestones, rubrics, and results.
- Students form teams, propose topics, submit versioned work, and see their own published marks.
- Guides decide on topics and review assigned submissions.
- The dashboard shows the most urgent status, its reason, waiting time, and the next actor. Reminders are limited to one per team per local day.
- Password sign-in is rate-limited by source IP. Dashboard filters use locally served HTMX with a regular form fallback.
- Milestone rubric weights must total 100%. A student's weighted total is `milestone maximum * sum((criterion score / criterion maximum) * (criterion weight / 100))`.
- Private uploads accept PDF, DOCX, PPTX, or ZIP files, with a 20 MiB upper limit; a requirement can set a lower limit and accepted type. Files are served only by a permission-checked download view.
- CSV exports are available to the owning coordinator after marks are published and locked. Formula-leading cells are neutralized.

## Phase status

Phases 1–6 are implemented: tenant foundation and invites; batches, CSV roster import, and teams; topic and guide workflows; versioned submissions, reviews, and marks; status dashboard, reminders, and export; demo seed, deployment baseline, and backup instructions.
