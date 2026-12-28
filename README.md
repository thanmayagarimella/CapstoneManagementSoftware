# Capstone project management

Phase 1 foundation for a university-scoped capstone management application.

## Requirements

- Python 3.12–3.14
- PostgreSQL 14 or newer

## Local setup

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:DJANGO_DEBUG = "true"
$env:DJANGO_SECRET_KEY = "local-development-only"
$env:POSTGRES_DB = "capstone"
$env:POSTGRES_USER = "capstone"
$env:POSTGRES_PASSWORD = "local-password"
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

The initial superuser is the platform admin. University registration creates a pending coordinator account; platform admins approve the university before the coordinator can sign in. Coordinators can create departments and issue seven-day invites for users in their assigned departments.

Run the test suite with `$env:DJANGO_TEST_SQLITE = "true"; pytest` for the local SQLite verification path. PostgreSQL connection settings are `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, and `POSTGRES_PORT`. In non-debug mode, `DJANGO_SECRET_KEY` is required. SQLite mode is intended for tests only.

## Phase status

- Phase 1: tenant foundation complete.
- Phase 2: batches, roster import, and teams complete.
- Phase 3: topic proposals, guide preferences, assignment, and decisions complete.
- Phase 4: milestones, private versioned submissions, reviews, rubric marks, publishing, and locking complete.
- Phase 5: the status dashboard, reminders, and safe CSV export complete.

Milestone rubric weights must total 100%. A student's weighted total is `milestone maximum × Σ((criterion score ÷ criterion maximum) × (criterion weight ÷ 100))`. Each team has one reviewer per milestone. Private uploads accept PDF, DOCX, PPTX, or ZIP files, with a 20 MiB upper limit; each requirement can set a lower limit and accepted type. The app stores uploads outside static/media routes and serves them only through the permission-checked download view.

Reminder emails use Django's console backend in debug mode. For delivery, configure `DJANGO_EMAIL_BACKEND`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`, and `DEFAULT_FROM_EMAIL`. The dashboard sends an in-app notification even when email delivery fails. A database constraint limits reminders to one per team per local calendar day. CSV exports are available to the owning coordinator after marks are published and locked.
