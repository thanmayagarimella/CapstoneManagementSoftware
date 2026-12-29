import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from core.invitation_mail import process_queue


class Command(BaseCommand):
    help = "Deliver queued university invitations."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true")

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            count = process_queue()
            if not count:
                if not options["watch"]:
                    return
                time.sleep(5)
