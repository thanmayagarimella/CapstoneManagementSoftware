"""Temporary Render preview with a separate database and password-protected roles."""
import os
from .settings import *  # noqa: F403

DEBUG = False
DEMO_LOGIN_ENABLED = False
ALLOWED_HOSTS = [os.environ["RENDER_EXTERNAL_HOSTNAME"]]
CSRF_TRUSTED_ORIGINS = ["https://" + ALLOWED_HOSTS[0]]
SECURE_REDIRECT_EXEMPT = [r"^healthz/$"]
SECURE_HSTS_SECONDS = 3600
EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend"
INVITE_EMAIL_KEY = ""
INVITE_BASE_URL = ""
MIDDLEWARE.insert(1, "whitenoise.middleware.WhiteNoiseMiddleware")
