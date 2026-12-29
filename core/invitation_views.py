from datetime import timedelta
import secrets

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST, require_http_methods

from . import invitation_mail as mail
from .models import InvitationSender, Invite, User


def scoped_invites(user):
    if user.role != User.Role.COORDINATOR:
        raise Http404
    return Invite.objects.filter(university=user.university, department__in=user.visible_departments())


@login_required
@sensitive_post_parameters("password")
@require_http_methods(["GET", "POST"])
def email_settings(request):
    if request.user.role != User.Role.COORDINATOR:
        raise Http404
    university = request.user.university
    sender = InvitationSender.objects.filter(university=university).first()
    error = ""
    if request.method == "POST":
        host = request.POST.get("host")
        address = request.POST.get("address", "").strip()
        username = request.POST.get("username", "").strip() or address
        password = request.POST.get("password", "")
        port = request.POST.get("port")
        if host == "default":
            InvitationSender.objects.filter(university=university).delete()
        else:
            try:
                validate_email(address)
                if host not in mail.hosts() or port not in ("465", "587") or not password or len(username) > 254:
                    raise ValidationError("Invalid settings")
                encrypted = mail.key().encrypt(password.encode()).decode()
            except ValidationError:
                error = "Choose a server and enter a valid sender address and SMTP credentials."
            except (ValueError, TypeError):
                error = "Ask the platform administrator to configure the email encryption key."
            else:
                InvitationSender.objects.update_or_create(university=university, defaults={
                    "host": host, "port": int(port), "username": username,
                    "address": address, "encrypted_password": encrypted,
                })
        if not error:
            messages.success(request, "University invitation settings saved.")
            return redirect("invitation_settings")
    return render(request, "core/invitation_settings.html", {
        "sender": sender, "error": error, "hosts": mail.hosts(), "can_store": bool(settings.INVITE_EMAIL_KEY),
        "issue": mail.mail_issue(university),
    })


@login_required
def invitation_history(request):
    invites = scoped_invites(request.user).select_related("batch").order_by("-created_at")
    return render(request, "core/invitation_history.html", {
        "page": Paginator(invites, 30).get_page(request.GET.get("page")), "now": timezone.now(),
        "issue": mail.mail_issue(request.user.university),
    })


@login_required
@require_POST
def replace_invitation(request, pk):
    with transaction.atomic():
        invite = get_object_or_404(scoped_invites(request.user).select_for_update(), pk=pk, status=Invite.Status.OPEN)
        if invite.delivery in (Invite.Delivery.QUEUED, Invite.Delivery.SENDING):
            messages.info(request, "This invitation is already in the email queue.")
            return redirect("invitation_history")
        email = request.POST.get("delivery") == "email"
        if email and mail.mail_issue(request.user.university):
            messages.error(request, "Check your invitation email settings first.")
            return redirect("invitation_settings")
        token = secrets.token_urlsafe(32)
        invite.token_hash = Invite.hash_token(token)
        invite.expires_at = timezone.now() + timedelta(days=7)
        invite.delivery = Invite.Delivery.MANUAL
        invite.delivery_updated = timezone.now()
        invite.save(update_fields=["token_hash", "expires_at", "delivery", "delivery_updated"])
        if email:
            mail.queue(invite, invite.recipient_name)
            messages.success(request, "A replacement invitation was queued.")
            return redirect("invitation_history")
    return render(request, "core/roster_results.html", {
        "batch": invite.batch, "replacement": True,
        "rows": [{"email": invite.email, "role": invite.role, "name": invite.recipient_name,
                  "invite_url": request.build_absolute_uri(reverse("accept_invite", args=[token]))}],
    })
