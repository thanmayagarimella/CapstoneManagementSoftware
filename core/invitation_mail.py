import logging
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.core.mail.backends.smtp import EmailBackend
from django.core.validators import URLValidator, validate_email
from django.urls import reverse
from django.utils import timezone

from .models import InvitationSender, Invite

PROVIDERS = {"smtp.gmail.com": "Gmail", "smtp.office365.com": "Microsoft 365"}
logger = logging.getLogger(__name__)


def hosts():
    return {**{host: host for host in settings.INVITE_SMTP_HOSTS}, **PROVIDERS}


def key():
    return Fernet(settings.INVITE_EMAIL_KEY)


def mail_issue(university):
    try:
        URLValidator(schemes=["https"])(settings.INVITE_BASE_URL)
        url = urlsplit(settings.INVITE_BASE_URL)
        if url.username or url.password or url.query or url.fragment or url.hostname in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError
    except (ValidationError, ValueError):
        return "A platform administrator must configure a public HTTPS address for invitation links."
    sender = InvitationSender.objects.filter(university=university).first()
    if sender:
        if sender.host not in hosts() or not settings.INVITE_EMAIL_KEY:
            return "The university sender needs to be configured again."
    else:
        try:
            validate_email(settings.DEFAULT_FROM_EMAIL)
        except ValidationError:
            return "Choose a university sender or configure the application sender."
        if settings.EMAIL_BACKEND != "django.core.mail.backends.smtp.EmailBackend" or not settings.EMAIL_HOST:
            return "The application sender is unavailable. Configure a university sender."
    return ""


def queue(invite, name=""):
    invite.delivery = Invite.Delivery.QUEUED
    invite.delivery_updated = timezone.now()
    invite.recipient_name = name
    invite.save(update_fields=["delivery", "delivery_updated", "recipient_name"])


def deliver(invite_id):
    now = timezone.now()
    pending = Invite.objects.filter(pk=invite_id, status=Invite.Status.OPEN, delivery=Invite.Delivery.QUEUED)
    if not pending.update(delivery=Invite.Delivery.SENDING, delivery_updated=now):
        return
    active = Invite.objects.filter(pk=invite_id, delivery=Invite.Delivery.SENDING, delivery_updated=now)
    try:
        invite = active.select_related("university", "batch__department").get()
        if not invite.is_usable() or mail_issue(invite.university):
            raise ValueError("Invitation unavailable")
        sender = InvitationSender.objects.filter(university=invite.university).first()
        connection = None
        address = settings.DEFAULT_FROM_EMAIL
        if sender:
            if sender.host not in hosts() or sender.port not in (465, 587):
                raise ValueError("Sender unavailable")
            address = sender.address
            connection = EmailBackend(
                host=sender.host, port=sender.port, username=sender.username,
                password=key().decrypt(sender.encrypted_password.encode()).decode(),
                use_tls=sender.port == 587, use_ssl=sender.port == 465, timeout=settings.EMAIL_TIMEOUT,
            )
        token = secrets.token_urlsafe(32)
        if not active.filter(status=Invite.Status.OPEN).update(token_hash=Invite.hash_token(token)):
            return
        link = settings.INVITE_BASE_URL + reverse("accept_invite", args=[token])
        group = f" for {invite.batch.name}" if invite.batch else ""
        greeting = f"Hello {invite.recipient_name}," if invite.recipient_name else "Hello,"
        message = EmailMessage(
            subject=f"Capstone invitation from {invite.university.name}",
            body=(f"{greeting}\n\n{invite.university.name} invited you to join as a {invite.role}{group}.\n\n"
                  f"Create your account using this personal link:\n{link}\n\n"
                  f"This link expires {invite.expires_at:%d %b %Y, %H:%M UTC}. Please do not forward it."),
            from_email=address, to=[invite.email], connection=connection,
        )
        if message.send() != 1:
            raise ValueError("Message not accepted")
    except Exception as error:
        logger.warning("Invitation %s failed (%s)", invite_id, type(error).__name__)
        active.update(delivery=Invite.Delivery.FAILED, delivery_updated=timezone.now())
    else:
        active.update(delivery=Invite.Delivery.SENT, delivery_updated=timezone.now())


def process_queue():
    Invite.objects.filter(
        delivery=Invite.Delivery.SENDING, delivery_updated__lt=timezone.now() - timedelta(minutes=15)
    ).update(delivery=Invite.Delivery.FAILED)
    ids = Invite.objects.filter(status=Invite.Status.OPEN, delivery=Invite.Delivery.QUEUED).order_by("delivery_updated").values_list("pk", flat=True)[:50]
    for pk in list(ids):
        deliver(pk)
    return len(ids)
