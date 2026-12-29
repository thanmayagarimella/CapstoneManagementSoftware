import os

from django.core.management import BaseCommand, CommandError, call_command
from django.db import transaction

from core.models import University, User


class Command(BaseCommand):
    help = "Initialize the isolated Render preview with password-protected sample roles."

    @transaction.atomic
    def handle(self, *args, **kwargs):
        password = os.environ.get("DEMO_ACCESS_PASSWORD", "")
        if os.environ.get("DJANGO_SETTINGS_MODULE") != "config.render_demo" or len(password) < 20:
            raise CommandError("Requires Render preview settings and a generated preview password.")
        if not University.objects.filter(is_demo=True).exists():
            if University.objects.exists():
                raise CommandError("Use a fresh database for the preview.")
            call_command("seed_demo")
        for name in ("coordinator", "guide.one", "student.01"):
            user = User.objects.get(email=f"{name}@demo.capstone.test", university__is_demo=True)
            if not user.check_password(password):
                user.set_password(password)
                user.save(update_fields=["password"])
