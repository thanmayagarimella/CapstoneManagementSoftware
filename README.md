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
