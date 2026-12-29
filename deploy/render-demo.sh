#!/bin/sh
set -eu
python manage.py migrate --noinput
python manage.py collectstatic --noinput
python manage.py prepare_preview
exec gunicorn config.wsgi:application --bind "0.0.0.0:${PORT:-10000}" --workers 2
