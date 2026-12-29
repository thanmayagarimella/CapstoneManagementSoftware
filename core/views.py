import os
import logging
import hmac
import ipaddress
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.core.mail import send_mail
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.contrib.auth.decorators import login_required
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.models import Count, Max, Q
from django.http import FileResponse, Http404, HttpResponse, HttpResponseNotAllowed
from django.utils.cache import patch_vary_headers
from django.utils.dateparse import parse_datetime
from django.utils.http import url_has_allowed_host_and_scheme
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.urls import reverse

from .models import AuditEvent, Batch, BatchMembership, CriterionMark, Department, GuideAssignment, GuidePreference, InAppNotification, Invite, LoginThrottle, Milestone, MilestoneFileRequirement, MilestoneReviewer, Reminder, Review, RubricCriterion, Submission, SubmissionFile, Team, TeamInvitation, TeamMembership, TopicDecision, TopicProposal, University, User
from .services import preview_roster, review_is_complete, rubric_weight_total, weighted_total
from . import invitation_mail
from .storage import private_storage
from .validators import MAX_UPLOAD_BYTES, file_extension, validate_uploaded_file
from .csv_export import render_csv
from .status_rules import STATUS_PRIORITY, evaluate_team

logger = logging.getLogger(__name__)


def healthz(request):
    try:
        connection.ensure_connection()
    except DatabaseError:
        return HttpResponse("unavailable", status=503, content_type="text/plain")
    return HttpResponse("ok", content_type="text/plain")


def login_view(request, admin_login=False):
    next_url = request.POST.get("next", "") if request.method == "POST" else request.GET.get("next", "")
    context = {"demo_login_enabled": settings.DEMO_LOGIN_ENABLED and not admin_login, "next": next_url}
    if request.method == "GET":
        return render(request, "core/login.html", context)
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    throttle_key = _login_throttle_key(request)
    now = timezone.now()
    LoginThrottle.objects.filter(updated_at__lt=now - timedelta(days=1)).delete()
    if LoginThrottle.objects.filter(key_digest=throttle_key, blocked_until__gt=now).exists():
        messages.error(request, "Too many sign-in attempts. Try again later.")
        return render(request, "core/login.html", {"demo_login_enabled": settings.DEMO_LOGIN_ENABLED}, status=429)
    user = authenticate(request, username=request.POST.get("email", "").strip().lower(), password=request.POST.get("password", ""))
    if user is None or (admin_login and not user.is_staff) or (user.role != User.Role.PLATFORM_ADMIN and user.university.status != University.Status.APPROVED):
        _record_login_failure(throttle_key, now)
        messages.error(request, "Invalid credentials or university not yet approved.")
        return render(request, "core/login.html", context, status=400)
    LoginThrottle.objects.filter(key_digest=throttle_key).delete()
    login(request, user)
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(next_url)
    return redirect("home")


def _login_throttle_key(request):
    remote_ip = request.META.get("REMOTE_ADDR", "")
    if settings.LOGIN_RATE_LIMIT_TRUST_X_REAL_IP:
        remote_ip = request.META.get("HTTP_X_REAL_IP", remote_ip)
    try:
        normalized_ip = ipaddress.ip_address(remote_ip).compressed
    except ValueError:
        normalized_ip = "unknown"
    digest = hmac.new(settings.SECRET_KEY.encode("utf-8"), normalized_ip.encode("utf-8"), "sha256")
    return digest.hexdigest()


def _record_login_failure(key_digest, now):
    window = timedelta(seconds=settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS)
    with transaction.atomic():
        row, _ = LoginThrottle.objects.get_or_create(
            key_digest=key_digest,
            defaults={"window_started_at": now, "attempt_count": 0},
        )
        row = LoginThrottle.objects.select_for_update().get(pk=row.pk)
        if row.window_started_at <= now - window or (row.blocked_until and row.blocked_until <= now):
            row.window_started_at = now
            row.attempt_count = 1
            row.blocked_until = None
        else:
            row.attempt_count += 1
        if row.attempt_count >= settings.LOGIN_RATE_LIMIT_ATTEMPTS:
            row.blocked_until = now + timedelta(seconds=settings.LOGIN_RATE_LIMIT_LOCK_SECONDS)
        row.save(update_fields=["window_started_at", "attempt_count", "blocked_until", "updated_at"])


def demo_login(request, role):
    if not settings.DEMO_LOGIN_ENABLED or request.method != "POST" or role not in {User.Role.COORDINATOR, User.Role.GUIDE, User.Role.STUDENT}:
        raise Http404
    user = User.objects.filter(
        role=role, is_active=True, university__is_demo=True, university__status=University.Status.APPROVED,
    ).order_by("email").first()
    if not user:
        raise Http404
    login(request, user)
    return redirect("dashboard")


@login_required
def logout_view(request):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    logout(request)
    return redirect("login")


@login_required
def home(request):
    if request.user.role == User.Role.PLATFORM_ADMIN:
        return redirect("university_list")
    return redirect("dashboard")


def register_university(request):
    if request.method == "GET":
        return render(request, "core/register_university.html")
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    name = request.POST.get("university_name", "").strip()
    user_name = request.POST.get("name", "").strip()
    email = request.POST.get("email", "").strip().lower()
    password = request.POST.get("password", "")
    if not all([name, user_name, email, password]):
        return render(request, "core/register_university.html", {"error": "All fields are required."}, status=400)
    try:
        validate_password(password)
    except ValidationError as exc:
        return render(request, "core/register_university.html", {"error": "; ".join(exc.messages)}, status=400)
    if University.objects.filter(name__iexact=name).exists() or User.objects.filter(email__iexact=email).exists():
        return render(request, "core/register_university.html", {"error": "University or email already registered."}, status=400)
    with transaction.atomic():
        university = University.objects.create(name=name)
        user = User.objects.create_user(email=email, password=password, name=user_name, role=User.Role.COORDINATOR, university=university, is_active=False)
    messages.success(request, "Registration submitted. Sign-in will be available after platform approval.")
    return redirect("login")


@login_required
def university_list(request):
    if request.user.role != User.Role.PLATFORM_ADMIN:
        raise Http404
    universities = University.objects.order_by("created_at")
    return render(request, "core/universities.html", {"universities": universities})


@login_required
def approve_university(request, university_id):
    if request.user.role != User.Role.PLATFORM_ADMIN:
        raise Http404
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    with transaction.atomic():
        university = get_object_or_404(University.objects.select_for_update(), pk=university_id)
        university.status = University.Status.APPROVED
        university.approved_at = timezone.now()
        university.save(update_fields=["status", "approved_at"])
        User.objects.filter(university=university, role=User.Role.COORDINATOR).update(is_active=True)
    return redirect("university_list")


@login_required
def department_list(request):
    if request.user.role != User.Role.COORDINATOR:
        raise Http404
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        if not name:
            return render(request, "core/departments.html", {"departments": request.user.visible_departments(), "error": "Department name is required."}, status=400)
        department = Department.objects.create(university=request.user.university, name=name)
        request.user.managed_departments.add(department)
        return redirect("department_list")
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET", "POST"])
    departments = request.user.visible_departments().order_by("name")
    return render(request, "core/departments.html", {"departments": departments})


@login_required
def batch_list(request):
    if request.user.role != User.Role.COORDINATOR:
        raise Http404
    departments = request.user.visible_departments()
    if request.method == "POST":
        try:
            department = get_object_or_404(departments, pk=int(request.POST.get("department", "")))
            minimum = int(request.POST.get("min_team_size", "2"))
            maximum = int(request.POST.get("max_team_size", "5"))
            load_limit = int(request.POST.get("guide_load_limit", "5"))
            review_days = int(request.POST.get("review_time_limit_days", "14"))
            if not 1 <= minimum <= maximum <= 50 or not 1 <= load_limit <= 100 or not 1 <= review_days <= 365:
                raise ValueError
        except (TypeError, ValueError):
            return render(request, "core/batches.html", {"batches": Batch.objects.filter(department__in=departments), "departments": departments, "error": "Select an accessible department and use team sizes 1–50, load limit 1–100, and review days 1–365."}, status=400)
        name = request.POST.get("name", "").strip()
        guide_label = request.POST.get("guide_label", "Guide").strip()
        policy = request.POST.get("late_policy", Batch.LatePolicy.ACCEPT_FLAG)
        if not name or len(name) > 120 or not guide_label or len(guide_label) > 40 or policy not in Batch.LatePolicy.values:
            return render(request, "core/batches.html", {"batches": Batch.objects.filter(department__in=departments), "departments": departments, "error": "Batch name, guide label, or late policy is invalid."}, status=400)
        try:
            Batch.objects.create(
                department=department, name=name, min_team_size=minimum, max_team_size=maximum,
                guide_load_limit=load_limit, review_time_limit_days=review_days,
                late_policy=policy, guide_label=guide_label,
            )
        except IntegrityError:
            return render(request, "core/batches.html", {"batches": Batch.objects.filter(department__in=departments), "departments": departments, "error": "A batch with this name already exists in that department."}, status=400)
        return redirect("batch_list")
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET", "POST"])
    batches = Batch.objects.filter(department__in=departments).select_related("department").order_by("department__name", "name")
    return render(request, "core/batches.html", {"batches": batches, "departments": departments})


def _owned_batch(request, batch_id):
    if request.user.role != User.Role.COORDINATOR:
        raise Http404
    return get_object_or_404(Batch.objects.select_related("department__university"), pk=batch_id, department__in=request.user.visible_departments())


@login_required
def roster_import(request, batch_id):
    batch = _owned_batch(request, batch_id)
    if request.method == "GET":
        return render(request, "core/roster_import.html", {"batch": batch})
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    upload = request.FILES.get("file")
    if not upload:
        return render(request, "core/roster_import.html", {"batch": batch, "error": "Choose an Excel or CSV file."}, status=400)
    rows, error = preview_roster(upload, batch)
    if error:
        return render(request, "core/roster_import.html", {"batch": batch, "error": error}, status=400)
    import secrets
    key = secrets.token_urlsafe(24)
    request.session[f"roster_preview_{key}"] = {
        "batch_id": batch.pk, "user_id": request.user.pk, "created_at": timezone.now().timestamp(), "rows": rows,
    }
    return render(request, "core/roster_preview.html", {
        "batch": batch, "rows": rows, "preview_key": key, "ready": sum(not row["errors"] for row in rows),
        "issue": invitation_mail.mail_issue(request.user.university),
    })


@login_required
def confirm_roster_import(request, batch_id):
    batch = _owned_batch(request, batch_id)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    key = request.POST.get("preview_key", "")
    session_key = f"roster_preview_{key}"
    preview = request.session.get(session_key)
    if not preview or preview["batch_id"] != batch.pk or preview["user_id"] != request.user.pk or timezone.now().timestamp() - preview["created_at"] > 900:
        raise Http404
    send = request.POST.get("delivery") == "email"
    if send and invitation_mail.mail_issue(request.user.university):
        messages.error(request, "Check email settings before sending invitations.")
        return redirect("invitation_settings")
    results = []
    for row in preview["rows"]:
        errors = list(row["errors"])
        if not errors:
            if User.objects.filter(email__iexact=row["email"]).exists():
                errors.append("Email already has an account.")
            if Invite.objects.filter(university=batch.department.university, status=Invite.Status.OPEN, email__iexact=row["email"]).exists():
                errors.append("Email already has an open invite for this batch.")
            if row["roll_number"] and User.objects.filter(university=batch.department.university, roll_number__iexact=row["roll_number"]).exists():
                errors.append("Roll number is already in use at this university.")
        invite_url = None
        if not errors:
            try:
                invite, token = Invite.issue(
                    university=batch.department.university, email=row["email"], role=row["role"],
                    created_by=request.user, department=batch.department, batch=batch, roll_number=row["roll_number"],
                )
                if send:
                    invitation_mail.queue(invite, row["name"])
                else:
                    invite_url = request.build_absolute_uri(f"/invites/{token}/")
            except IntegrityError:
                errors.append("A duplicate account or invite was created while this import was being confirmed.")
        results.append({**row, "errors": errors, "invite_url": invite_url})
    request.session.pop(session_key, None)
    return render(request, "core/roster_results.html", {"batch": batch, "rows": results, "send": send})


def _student_batch_membership(request, batch_id):
    if request.user.role != User.Role.STUDENT:
        raise Http404
    return get_object_or_404(BatchMembership.objects.select_related("batch__department"), batch_id=batch_id, user=request.user, role=BatchMembership.Role.STUDENT)


@login_required
def batch_teams(request, batch_id):
    membership = _student_batch_membership(request, batch_id)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    own_membership = TeamMembership.objects.filter(batch=membership.batch, student=request.user).select_related("team").first()
    teams = Team.objects.filter(batch=membership.batch).prefetch_related("memberships__student").order_by("name")
    return render(request, "core/teams.html", {"batch": membership.batch, "teams": teams, "own_membership": own_membership})


@login_required
def create_team(request, batch_id):
    membership = _student_batch_membership(request, batch_id)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if TeamMembership.objects.filter(batch=membership.batch, student=request.user).exists():
        raise Http404
    name = request.POST.get("name", "").strip()
    if not name or len(name) > 120:
        return render(request, "core/teams.html", {"batch": membership.batch, "error": "Team name is required and must be at most 120 characters."}, status=400)
    with transaction.atomic():
        locked = BatchMembership.objects.select_for_update().get(pk=membership.pk)
        if TeamMembership.objects.filter(batch=locked.batch, student=request.user).exists():
            raise Http404
        try:
            team = Team.objects.create(batch=locked.batch, name=name, created_by=request.user)
        except IntegrityError:
            return render(request, "core/teams.html", {"batch": membership.batch, "error": "That team name is already used in this batch."}, status=400)
        TeamMembership.objects.create(batch=locked.batch, team=team, student=request.user)
    return redirect("batch_teams", batch_id=batch_id)


@login_required
def invite_to_team(request, team_id):
    if request.user.role != User.Role.STUDENT:
        raise Http404
    team = get_object_or_404(Team.objects.select_related("batch"), pk=team_id)
    if not TeamMembership.objects.filter(team=team, student=request.user, batch=team.batch).exists():
        raise Http404
    if request.method == "GET":
        return render(request, "core/team_invite.html", {"team": team})
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    email = request.POST.get("email", "").strip().lower()
    batch_member = BatchMembership.objects.filter(batch=team.batch, user__email__iexact=email, role=BatchMembership.Role.STUDENT).select_related("user").first()
    if not batch_member or TeamMembership.objects.filter(batch=team.batch, student=batch_member.user).exists():
        return render(request, "core/team_invite.html", {"team": team, "error": "Invite a student in this batch who is not already on a team."}, status=400)
    if team.memberships.count() >= team.batch.max_team_size:
        return render(request, "core/team_invite.html", {"team": team, "error": "This team has reached its maximum size."}, status=400)
    try:
        _, token = TeamInvitation.issue(team=team, email=batch_member.user.email, invited_by=request.user)
    except IntegrityError:
        return render(request, "core/team_invite.html", {"team": team, "error": "An open invite already exists for this student."}, status=400)
    return render(request, "core/team_invite.html", {"team": team, "invite_url": request.build_absolute_uri(f"/team-invites/{token}/accept/")})


def _usable_team_invitation(token):
    invitation = get_object_or_404(TeamInvitation.objects.select_related("team__batch"), token_hash=Invite.hash_token(token))
    if not invitation.is_usable():
        raise Http404
    return invitation


@login_required
def accept_team_invite(request, token):
    invitation = _usable_team_invitation(token)
    if request.method == "GET":
        if request.user.email.lower() != invitation.email.lower():
            raise Http404
        return render(request, "core/accept_team_invite.html", {"invitation": invitation})
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    with transaction.atomic():
        invitation = get_object_or_404(TeamInvitation.objects.select_for_update().select_related("team__batch"), token_hash=Invite.hash_token(token))
        team = Team.objects.select_for_update().get(pk=invitation.team_id)
        if not invitation.is_usable() or request.user.email.lower() != invitation.email.lower():
            raise Http404
        batch_member = BatchMembership.objects.select_for_update().filter(batch=team.batch, user=request.user, role=BatchMembership.Role.STUDENT).first()
        if not batch_member:
            raise Http404
        if TeamMembership.objects.filter(batch=team.batch, student=request.user).exists():
            return render(request, "core/accept_team_invite.html", {"invitation": invitation, "error": "You already belong to a team in this batch."}, status=400)
        if team.memberships.count() >= team.batch.max_team_size:
            return render(request, "core/accept_team_invite.html", {"invitation": invitation, "error": "This team has reached its maximum size."}, status=400)
        TeamMembership.objects.create(batch=team.batch, team=team, student=request.user)
        invitation.status = TeamInvitation.Status.USED
        invitation.used_at = timezone.now()
        invitation.save(update_fields=["status", "used_at"])
    return redirect("batch_teams", batch_id=team.batch_id)


@login_required
def place_student(request, batch_id, team_id, student_id):
    batch = _owned_batch(request, batch_id)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    with transaction.atomic():
        team = get_object_or_404(Team.objects.select_for_update(), pk=team_id, batch=batch)
        student_membership = get_object_or_404(BatchMembership.objects.select_for_update().select_related("user"), batch=batch, user_id=student_id, role=BatchMembership.Role.STUDENT)
        if TeamMembership.objects.filter(batch=batch, student=student_membership.user).exists():
            return render(request, "core/team_place.html", {"batch": batch, "team": team, "error": "Student is already on a team in this batch."}, status=400)
        if team.memberships.count() >= batch.max_team_size:
            return render(request, "core/team_place.html", {"batch": batch, "team": team, "error": "This team has reached its maximum size."}, status=400)
        TeamMembership.objects.create(batch=batch, team=team, student=student_membership.user)
    return redirect("coordinator_batch_teams", batch_id=batch.pk)


@login_required
def coordinator_batch_teams(request, batch_id):
    batch = _owned_batch(request, batch_id)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    teams = Team.objects.filter(batch=batch).prefetch_related("memberships__student").order_by("name")
    assigned_ids = TeamMembership.objects.filter(batch=batch).values_list("student_id", flat=True)
    unassigned = BatchMembership.objects.filter(batch=batch, role=BatchMembership.Role.STUDENT).exclude(user_id__in=assigned_ids).select_related("user")
    return render(request, "core/coordinator_teams.html", {"batch": batch, "teams": teams, "unassigned": unassigned})


@login_required
def student_batches(request):
    if request.user.role != User.Role.STUDENT:
        raise Http404
    memberships = BatchMembership.objects.filter(user=request.user, role=BatchMembership.Role.STUDENT, batch__department__university=request.user.university).select_related("batch", "batch__department").order_by("batch__name")
    return render(request, "core/student_batches.html", {"memberships": memberships})


def _student_team(request, team_id):
    if request.user.role != User.Role.STUDENT:
        raise Http404
    membership = get_object_or_404(TeamMembership.objects.select_related("team__batch__department"), team_id=team_id, student=request.user)
    if membership.team.batch.department.university_id != request.user.university_id:
        raise Http404
    return membership.team


@login_required
def topic_proposal(request, team_id):
    team = _student_team(request, team_id)
    latest = team.topic_proposals.first()
    if request.method == "GET":
        proposals = team.topic_proposals.select_related().order_by("-version")
        decision = TopicDecision.objects.filter(proposal__team=team).select_related("guide").order_by("-created_at").first()
        return render(request, "core/topic_proposal.html", {"team": team, "latest": latest, "proposals": proposals, "decision": decision})
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    title = request.POST.get("title", "").strip()
    abstract = request.POST.get("abstract", "").strip()
    if not title or len(title) > 250 or not abstract or len(abstract) > 10000:
        return render(request, "core/topic_proposal.html", {"team": team, "latest": latest, "error": "Title is required (max 250 characters) and abstract is required (max 10,000 characters)."}, status=400)
    with transaction.atomic():
        locked_team = Team.objects.select_for_update().get(pk=team.pk)
        current = locked_team.topic_proposals.first()
        if current and current.status not in {TopicProposal.Status.CHANGES_REQUESTED, TopicProposal.Status.REJECTED}:
            return render(request, "core/topic_proposal.html", {"team": team, "latest": current, "error": "A new version can be submitted after the guide requests changes or rejects the topic."}, status=400)
        version = (current.version + 1) if current else 1
        proposal = TopicProposal.objects.create(team=locked_team, version=version, title=title, abstract=abstract)
    return redirect("topic_proposal", team_id=team.pk)


@login_required
def guide_preferences(request, team_id):
    team = _student_team(request, team_id)
    active_assignment = GuideAssignment.objects.filter(team=team, active=True).first()
    guides = User.objects.filter(batch_memberships__batch=team.batch, batch_memberships__role=BatchMembership.Role.GUIDE).order_by("name", "email")
    preferences = team.guide_preferences.select_related("guide").order_by("rank")
    if request.method == "GET":
        return render(request, "core/guide_preferences.html", {"team": team, "guides": guides, "preferences": preferences, "locked": bool(active_assignment)})
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    if active_assignment:
        return render(request, "core/guide_preferences.html", {"team": team, "guides": guides, "preferences": preferences, "locked": True, "error": "Preferences are locked after guide assignment."}, status=400)
    ranked = []
    for guide in guides:
        raw_rank = request.POST.get(f"rank_{guide.pk}", "").strip()
        if raw_rank:
            try:
                rank = int(raw_rank)
            except ValueError:
                rank = 0
            if not 1 <= rank <= 5:
                return render(request, "core/guide_preferences.html", {"team": team, "guides": guides, "preferences": preferences, "error": "Guide ranks must be between 1 and 5."}, status=400)
            ranked.append((rank, guide))
    if len(ranked) > 5 or len({rank for rank, _ in ranked}) != len(ranked):
        return render(request, "core/guide_preferences.html", {"team": team, "guides": guides, "preferences": preferences, "error": "Use up to five distinct preference ranks."}, status=400)
    ranked.sort(key=lambda item: item[0])
    with transaction.atomic():
        locked_team = Team.objects.select_for_update().get(pk=team.pk)
        if GuideAssignment.objects.filter(team=locked_team, active=True).exists():
            raise Http404
        locked_team.guide_preferences.all().delete()
        for rank, guide in ranked:
            GuidePreference.objects.create(team=locked_team, guide=guide, rank=rank)
    return redirect("guide_preferences", team_id=team.pk)


@login_required
def guide_assignment(request, team_id):
    if request.user.role != User.Role.COORDINATOR:
        raise Http404
    team = get_object_or_404(Team.objects.select_related("batch__department"), pk=team_id, batch__department__in=request.user.visible_departments())
    guide_memberships = BatchMembership.objects.filter(batch=team.batch, role=BatchMembership.Role.GUIDE, user__role=User.Role.GUIDE).select_related("user")
    guide_loads = {
        assignment["guide_id"]: assignment["load"]
        for assignment in GuideAssignment.objects.filter(active=True, team__batch=team.batch).values("guide_id").annotate(load=Count("id"))
    }
    guides = [{"user": membership.user, "load": guide_loads.get(membership.user_id, 0), "limit": team.batch.guide_load_limit} for membership in guide_memberships]
    current_assignment = GuideAssignment.objects.filter(team=team, active=True).select_related("guide").first()
    if request.method == "GET":
        return render(request, "core/guide_assignment.html", {"team": team, "guides": guides, "current_assignment": current_assignment, "preferences": team.guide_preferences.select_related("guide").order_by("rank"), "proposal": team.topic_proposals.first()})
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    try:
        guide_id = int(request.POST.get("guide_id", ""))
    except (TypeError, ValueError):
        return render(request, "core/guide_assignment.html", {"team": team, "guides": guides, "current_assignment": current_assignment, "error": "Choose an enrolled guide."}, status=400)
    with transaction.atomic():
        batch = Batch.objects.select_for_update().get(pk=team.batch_id)
        locked_team = Team.objects.select_for_update().get(pk=team.pk, batch=batch)
        if not locked_team.topic_proposals.exists():
            return render(request, "core/guide_assignment.html", {"team": team, "guides": guides, "current_assignment": current_assignment, "error": "Submit a topic proposal before assigning a guide."}, status=400)
        selected_membership = get_object_or_404(BatchMembership.objects.select_related("user"), batch=batch, user_id=guide_id, user__role=User.Role.GUIDE, role=BatchMembership.Role.GUIDE)
        current = GuideAssignment.objects.filter(team=locked_team, active=True).first()
        if current and current.guide_id == selected_membership.user_id:
            return redirect("guide_assignment", team_id=team.pk)
        current_load = GuideAssignment.objects.filter(active=True, guide=selected_membership.user, team__batch=batch).count()
        if current_load >= batch.guide_load_limit:
            return render(request, "core/guide_assignment.html", {"team": team, "guides": guides, "current_assignment": current_assignment, "error": "This guide has reached the batch load limit."}, status=400)
        old_guide_id = current.guide_id if current else None
        if current:
            current.active = False
            current.ended_at = timezone.now()
            current.save(update_fields=["active", "ended_at"])
        assignment = GuideAssignment.objects.create(team=locked_team, guide=selected_membership.user, assigned_by=request.user)
        AuditEvent.objects.create(
            university=batch.department.university, actor=request.user, event_type="guide_assignment.changed",
            object_type="team", object_id=locked_team.pk,
            details={"previous_guide_id": old_guide_id, "new_guide_id": assignment.guide_id},
        )
    return redirect("guide_assignment", team_id=team.pk)


@login_required
def guide_teams(request):
    if request.user.role != User.Role.GUIDE:
        raise Http404
    assignments = GuideAssignment.objects.filter(active=True, guide=request.user, team__batch__department__university=request.user.university).select_related("team", "team__batch", "team__batch__department").order_by("team__batch__name", "team__name")
    return render(request, "core/guide_teams.html", {"assignments": assignments})


@login_required
def topic_decision(request, team_id):
    if request.user.role != User.Role.GUIDE:
        raise Http404
    assignment_query = GuideAssignment.objects.filter(team_id=team_id, guide=request.user, active=True, team__batch__department__university=request.user.university)
    if request.method == "GET":
        assignment = get_object_or_404(assignment_query.select_related("team"))
        proposal = assignment.team.topic_proposals.first()
        if not proposal:
            raise Http404
        decision = TopicDecision.objects.filter(proposal=proposal).first()
        return render(request, "core/topic_decision.html", {"assignment": assignment, "proposal": proposal, "decision": decision})
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    choice = request.POST.get("decision", "")
    comment = request.POST.get("comment", "").strip()
    if choice not in TopicDecision.Decision.values or not comment or len(comment) > 4000:
        assignment = get_object_or_404(assignment_query.select_related("team"))
        proposal = assignment.team.topic_proposals.first()
        return render(request, "core/topic_decision.html", {"assignment": assignment, "proposal": proposal, "error": "Choose a decision and provide a comment of at most 4,000 characters."}, status=400)
    with transaction.atomic():
        assignment = get_object_or_404(assignment_query.select_for_update().select_related("team"))
        team = Team.objects.select_for_update().get(pk=assignment.team_id)
        proposal = team.topic_proposals.select_for_update().first()
        if not proposal or TopicDecision.objects.filter(proposal=proposal).exists():
            raise Http404
        decision = TopicDecision.objects.create(proposal=proposal, guide=request.user, decision=choice, comment=comment)
        proposal.status = choice
        proposal.save(update_fields=["status"])
        AuditEvent.objects.create(
            university=team.batch.department.university, actor=request.user, event_type="topic_decision.created",
            object_type="topic_proposal", object_id=proposal.pk,
            details={"decision_id": decision.pk, "decision": choice, "proposal_version": proposal.version},
        )
    return redirect("topic_decision", team_id=team_id)


def _owned_milestone(request, milestone_id):
    if request.user.role != User.Role.COORDINATOR:
        raise Http404
    return get_object_or_404(Milestone.objects.select_related("batch__department__university"), pk=milestone_id, batch__department__in=request.user.visible_departments())


def _parse_deadline(raw):
    value = parse_datetime(raw or "")
    if value is None:
        return None
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_current_timezone())
    return value


@login_required
def milestone_list(request, batch_id):
    batch = _owned_batch(request, batch_id)
    if request.method == "GET":
        milestones = batch.milestones.prefetch_related("criteria", "file_requirements").all()
        return render(request, "core/milestones.html", {"batch": batch, "milestones": milestones})
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    name = request.POST.get("name", "").strip()
    deadline = _parse_deadline(request.POST.get("deadline"))
    try:
        maximum_marks = Decimal(request.POST.get("maximum_marks", "100"))
    except (InvalidOperation, TypeError):
        maximum_marks = Decimal("0")
    if not name or len(name) > 160 or deadline is None or not maximum_marks.is_finite() or not Decimal("0") < maximum_marks <= Decimal("999999.99"):
        return render(request, "core/milestones.html", {"batch": batch, "milestones": batch.milestones.all(), "error": "Provide a name, deadline, and positive maximum marks."}, status=400)
    if Milestone.objects.filter(batch=batch, name=name).exists():
        return render(request, "core/milestones.html", {"batch": batch, "milestones": batch.milestones.all(), "error": "A milestone with this name already exists in the batch."}, status=400)
    milestone = Milestone.objects.create(batch=batch, name=name, deadline=deadline, maximum_marks=maximum_marks, created_by=request.user)
    return redirect("milestone_configure", milestone_id=milestone.pk)


@login_required
def milestone_configure(request, milestone_id):
    milestone = _owned_milestone(request, milestone_id)
    teams = Team.objects.filter(batch=milestone.batch).order_by("name")
    guides = User.objects.filter(batch_memberships__batch=milestone.batch, batch_memberships__role=BatchMembership.Role.GUIDE).order_by("name")
    reviewers = milestone.reviewer_assignments.select_related("team", "reviewer").order_by("team__name")
    locked_config = milestone.submissions.exists()
    return render(request, "core/milestone_configure.html", {
        "milestone": milestone, "teams": teams, "guides": guides, "reviewers": reviewers,
        "locked_config": locked_config, "weight_total": rubric_weight_total(milestone),
    })


@login_required
def add_rubric_criterion(request, milestone_id):
    milestone = _owned_milestone(request, milestone_id)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if milestone.submissions.exists() or milestone.published_at:
        return render(request, "core/milestone_configure.html", {"milestone": milestone, "error": "Rubric is locked after the first submission."}, status=400)
    name = request.POST.get("name", "").strip()
    description = request.POST.get("description", "").strip()
    try:
        max_marks = Decimal(request.POST.get("max_marks", ""))
        weight = Decimal(request.POST.get("weight", ""))
        if not max_marks.is_finite() or not weight.is_finite() or not Decimal("0") < max_marks <= Decimal("999999.99") or weight < 0 or weight > 100 or len(name) > 120 or len(description) > 2000:
            raise InvalidOperation
    except (InvalidOperation, TypeError, ValueError):
        return render(request, "core/milestone_configure.html", {"milestone": milestone, "error": "Enter a criterion name, positive maximum marks, and weight from 0 to 100."}, status=400)
    if not name:
        return render(request, "core/milestone_configure.html", {"milestone": milestone, "error": "Criterion name is required and must be unique."}, status=400)
    with transaction.atomic():
        locked = Milestone.objects.select_for_update().get(pk=milestone.pk)
        if locked.submissions.exists() or locked.published_at:
            return render(request, "core/milestone_configure.html", {"milestone": locked, "error": "Rubric is locked after the first submission."}, status=400)
        if locked.criteria.filter(name=name).exists():
            return render(request, "core/milestone_configure.html", {"milestone": locked, "error": "Criterion name must be unique."}, status=400)
        position = (locked.criteria.aggregate(max_position=Max("position"))["max_position"] or 0) + 1
        RubricCriterion.objects.create(milestone=locked, name=name, description=description, max_marks=max_marks, weight=weight, position=position)
    return redirect("milestone_configure", milestone_id=milestone.pk)


@login_required
def add_file_requirement(request, milestone_id):
    milestone = _owned_milestone(request, milestone_id)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if milestone.submissions.exists() or milestone.published_at:
        return render(request, "core/milestone_configure.html", {"milestone": milestone, "error": "File requirements are locked after the first submission."}, status=400)
    name = request.POST.get("name", "").strip()
    extension = request.POST.get("extension", "").lower().lstrip(".")
    try:
        max_size_mb = int(request.POST.get("max_size_mb", "20"))
    except (TypeError, ValueError):
        max_size_mb = 0
    max_size_limit_mb = MAX_UPLOAD_BYTES // (1024 * 1024)
    if not name or len(name) > 120 or extension not in MilestoneFileRequirement.ALLOWED_EXTENSIONS or not 1 <= max_size_mb <= max_size_limit_mb:
        return render(request, "core/milestone_configure.html", {"milestone": milestone, "error": "Enter a name, allowed file type, and size limit from 1 to 20 MiB."}, status=400)
    with transaction.atomic():
        locked = Milestone.objects.select_for_update().get(pk=milestone.pk)
        if locked.submissions.exists() or locked.published_at:
            return render(request, "core/milestone_configure.html", {"milestone": locked, "error": "File requirements are locked after the first submission."}, status=400)
        if locked.file_requirements.filter(name=name).exists():
            return render(request, "core/milestone_configure.html", {"milestone": locked, "error": "File requirement name must be unique."}, status=400)
        MilestoneFileRequirement.objects.create(milestone=locked, name=name, allowed_extensions=[extension], max_size_bytes=max_size_mb * 1024 * 1024, required=request.POST.get("required") == "on")
    return redirect("milestone_configure", milestone_id=milestone.pk)


@login_required
def assign_milestone_reviewer(request, milestone_id):
    milestone = _owned_milestone(request, milestone_id)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if milestone.submissions.exists() or milestone.published_at:
        return render(request, "core/milestone_configure.html", {"milestone": milestone, "error": "Reviewer assignments are locked after the first submission."}, status=400)
    try:
        team_id = int(request.POST.get("team_id", ""))
        reviewer_id = int(request.POST.get("reviewer_id", ""))
    except (TypeError, ValueError):
        return render(request, "core/milestone_configure.html", {"milestone": milestone, "error": "Choose a team and enrolled guide."}, status=400)
    with transaction.atomic():
        locked = Milestone.objects.select_for_update().get(pk=milestone.pk)
        if locked.submissions.exists() or locked.published_at:
            return render(request, "core/milestone_configure.html", {"milestone": locked, "error": "Reviewer assignments are locked after the first submission."}, status=400)
        team = get_object_or_404(Team, pk=team_id, batch=locked.batch)
        reviewer = get_object_or_404(User, pk=reviewer_id, role=User.Role.GUIDE, batch_memberships__batch=locked.batch, batch_memberships__role=BatchMembership.Role.GUIDE)
        previous = MilestoneReviewer.objects.filter(milestone=locked, team=team).first()
        assignment, _ = MilestoneReviewer.objects.update_or_create(milestone=locked, team=team, defaults={"reviewer": reviewer, "assigned_by": request.user})
        AuditEvent.objects.create(
            university=locked.batch.department.university, actor=request.user, event_type="milestone.reviewer_assigned",
            object_type="milestone", object_id=locked.pk,
            details={"team_id": team.pk, "previous_reviewer_id": previous.reviewer_id if previous else None, "reviewer_id": assignment.reviewer_id},
        )
    return redirect("milestone_configure", milestone_id=milestone.pk)


@login_required
def change_milestone_deadline(request, milestone_id):
    milestone = _owned_milestone(request, milestone_id)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    new_deadline = _parse_deadline(request.POST.get("deadline"))
    if new_deadline is None:
        return render(request, "core/milestone_configure.html", {"milestone": milestone, "error": "Enter a valid deadline."}, status=400)
    with transaction.atomic():
        locked = Milestone.objects.select_for_update().get(pk=milestone.pk)
        old_deadline = locked.deadline
        locked.deadline = new_deadline
        locked.save(update_fields=["deadline"])
        if old_deadline != new_deadline:
            AuditEvent.objects.create(
                university=locked.batch.department.university, actor=request.user, event_type="milestone.deadline_changed",
                object_type="milestone", object_id=locked.pk,
                details={"old_deadline": old_deadline.isoformat(), "new_deadline": new_deadline.isoformat()},
            )
    return redirect("milestone_configure", milestone_id=milestone.pk)


@login_required
def team_milestones(request, team_id):
    team = _student_team(request, team_id)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    milestones = team.batch.milestones.order_by("deadline", "name")
    return render(request, "core/team_milestones.html", {"team": team, "milestones": milestones})


@login_required
def milestone_submission(request, team_id, milestone_id):
    team = _student_team(request, team_id)
    milestone = get_object_or_404(Milestone, pk=milestone_id, batch=team.batch, batch__department__university=request.user.university)
    requirements = list(milestone.file_requirements.all())
    if request.method == "GET":
        submissions = team.submissions.filter(milestone=milestone).prefetch_related("files").order_by("-version")
        own_marks = []
        feedback = None
        latest = submissions.first()
        if milestone.published_at and latest:
            review = Review.objects.filter(submission=latest).first()
            if review:
                own_marks = list(CriterionMark.objects.filter(review=review, student=request.user).select_related("criterion"))
                feedback = review.feedback
        return render(request, "core/milestone_submission.html", {
            "team": team, "milestone": milestone, "requirements": requirements,
            "submissions": submissions, "latest": latest, "own_marks": own_marks,
            "feedback": feedback,
            "own_total": weighted_total(Review.objects.filter(submission=latest).first(), request.user, milestone) if milestone.published_at and latest and Review.objects.filter(submission=latest).exists() else None,
        })
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    if milestone.published_at:
        return render(request, "core/milestone_submission.html", {"team": team, "milestone": milestone, "requirements": requirements, "error": "Submissions are closed after marks are published."}, status=400)
    expected_keys = {f"requirement_{requirement.pk}" for requirement in requirements}
    if any(key not in expected_keys for key in request.FILES.keys()):
        return render(request, "core/milestone_submission.html", {"team": team, "milestone": milestone, "requirements": requirements, "error": "Upload files only for listed requirements."}, status=400)
    selected_files = []
    errors = []
    for requirement in requirements:
        files = request.FILES.getlist(f"requirement_{requirement.pk}")
        if len(files) > 1:
            errors.append(f"Upload one file for {requirement.name}.")
        elif requirement.required and not files:
            errors.append(f"{requirement.name} is required.")
        elif files:
            upload = files[0]
            extension = file_extension(upload.name)
            if extension not in requirement.allowed_extensions:
                errors.append(f"{requirement.name} accepts: {', '.join(requirement.allowed_extensions)}.")
            elif upload.size > requirement.max_size_bytes:
                errors.append(f"{requirement.name} exceeds its file size limit.")
            else:
                try:
                    validate_uploaded_file(upload)
                except ValidationError as exc:
                    errors.extend(exc.messages)
                else:
                    selected_files.append((requirement, upload))
    if errors:
        return render(request, "core/milestone_submission.html", {"team": team, "milestone": milestone, "requirements": requirements, "error": " ".join(errors)}, status=400)
    stored_names = []
    try:
        with transaction.atomic():
            locked_milestone = Milestone.objects.select_for_update().get(pk=milestone.pk)
            locked_batch = Batch.objects.select_for_update().get(pk=team.batch_id)
            locked_team = Team.objects.select_for_update().get(pk=team.pk)
            if locked_milestone.published_at:
                raise ValidationError("Submissions are closed after marks are published.")
            late = timezone.now() > locked_milestone.deadline
            if late and locked_batch.late_policy == Batch.LatePolicy.REJECT:
                raise ValidationError("The deadline has passed and this batch rejects late submissions.")
            current_version = Submission.objects.filter(team=locked_team, milestone=locked_milestone).aggregate(max_version=Max("version"))["max_version"] or 0
            submission = Submission.objects.create(team=locked_team, milestone=locked_milestone, version=current_version + 1, is_late=late)
            for requirement, upload in selected_files:
                original_name = os.path.basename(upload.name.replace("\\", "/"))[:255]
                file_row = SubmissionFile(submission=submission, requirement=requirement, file=upload, original_name=original_name, size_bytes=upload.size)
                file_row.save()
                stored_names.append(file_row.file.name)
    except ValidationError as exc:
        for stored_name in stored_names:
            private_storage.delete(stored_name)
        return render(request, "core/milestone_submission.html", {"team": team, "milestone": milestone, "requirements": requirements, "error": " ".join(exc.messages)}, status=400)
    except IntegrityError:
        for stored_name in stored_names:
            private_storage.delete(stored_name)
        return render(request, "core/milestone_submission.html", {"team": team, "milestone": milestone, "requirements": requirements, "error": "The submission could not be saved; refresh and try again."}, status=400)
    return redirect("milestone_submission", team_id=team.pk, milestone_id=milestone.pk)


def _latest_submission(team, milestone):
    return Submission.objects.filter(team=team, milestone=milestone).order_by("-version").first()


@login_required
def reviewer_submissions(request):
    if request.user.role != User.Role.GUIDE:
        raise Http404
    assignments = MilestoneReviewer.objects.filter(reviewer=request.user, milestone__batch__department__university=request.user.university).select_related("milestone", "team", "milestone__batch").order_by("milestone__deadline", "team__name")
    rows = []
    for assignment in assignments:
        submission = _latest_submission(assignment.team, assignment.milestone)
        rows.append({"assignment": assignment, "submission": submission, "review": Review.objects.filter(submission=submission).first() if submission else None})
    return render(request, "core/reviewer_submissions.html", {"rows": rows})


@login_required
def review_submission(request, submission_id):
    if request.user.role != User.Role.GUIDE:
        raise Http404
    submission = get_object_or_404(Submission.objects.select_related("team__batch__department", "milestone"), pk=submission_id, team__batch__department__university=request.user.university)
    get_object_or_404(MilestoneReviewer, milestone=submission.milestone, team=submission.team, reviewer=request.user)
    if _latest_submission(submission.team, submission.milestone).pk != submission.pk:
        raise Http404
    criteria = list(submission.milestone.criteria.all())
    members = list(TeamMembership.objects.filter(team=submission.team).select_related("student").order_by("student__name"))
    if request.method == "GET":
        review = Review.objects.filter(submission=submission).first()
        marks = {(mark.student_id, mark.criterion_id): mark for mark in CriterionMark.objects.filter(review=review)} if review else {}
        score_rows = [{"student": member.student, "criterion": criterion, "mark": marks.get((member.student_id, criterion.pk))} for member in members for criterion in criteria]
        return render(request, "core/review_submission.html", {"submission": submission, "criteria": criteria, "members": members, "review": review, "score_rows": score_rows})
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    if submission.milestone.published_at:
        return render(request, "core/review_submission.html", {"submission": submission, "criteria": criteria, "members": members, "error": "Published marks cannot be changed by a reviewer."}, status=400)
    if not criteria or rubric_weight_total(submission.milestone) != Decimal("100.00"):
        return render(request, "core/review_submission.html", {"submission": submission, "criteria": criteria, "members": members, "error": "The milestone rubric must have criteria whose weights total exactly 100%."}, status=400)
    feedback = request.POST.get("feedback", "").strip()
    if not feedback or len(feedback) > 10000:
        return render(request, "core/review_submission.html", {"submission": submission, "criteria": criteria, "members": members, "error": "Written feedback is required and must be at most 10,000 characters."}, status=400)
    submitted_marks = []
    for member in members:
        for criterion in criteria:
            raw_score = request.POST.get(f"mark_{member.student_id}_{criterion.id}", "")
            try:
                score = Decimal(raw_score)
            except (InvalidOperation, TypeError):
                return render(request, "core/review_submission.html", {"submission": submission, "criteria": criteria, "members": members, "error": f"Enter a mark for {member.student.name}, criterion {criterion.name}."}, status=400)
            if not score.is_finite() or score < 0 or score > criterion.max_marks:
                return render(request, "core/review_submission.html", {"submission": submission, "criteria": criteria, "members": members, "error": f"Marks for {criterion.name} must be from 0 to {criterion.max_marks}."}, status=400)
            submitted_marks.append((member.student, criterion, score))
    with transaction.atomic():
        locked_milestone = Milestone.objects.select_for_update().get(pk=submission.milestone_id)
        if locked_milestone.published_at:
            return render(request, "core/review_submission.html", {"submission": submission, "criteria": criteria, "members": members, "error": "Published marks cannot be changed by a reviewer."}, status=400)
        review, _ = Review.objects.get_or_create(submission=submission, defaults={"reviewer": request.user, "feedback": feedback})
        review.reviewer = request.user
        review.feedback = feedback
        review.save(update_fields=["reviewer", "feedback", "updated_at"])
        for student, criterion, score in submitted_marks:
            mark = CriterionMark.objects.filter(review=review, student=student, criterion=criterion).first()
            old_score = mark.score if mark else None
            if old_score == score:
                continue
            if mark:
                mark.score = score
                mark.updated_at = timezone.now()
            else:
                mark = CriterionMark(review=review, student=student, criterion=criterion, score=score)
            mark.full_clean()
            mark.save()
            AuditEvent.objects.create(
                university=submission.team.batch.department.university, actor=request.user,
                event_type="mark.changed", object_type="criterion_mark", object_id=mark.pk,
                details={"submission_id": submission.pk, "student_id": student.pk, "criterion_id": criterion.pk, "old_score": str(old_score) if old_score is not None else None, "new_score": str(score), "reason": "reviewer mark entry or revision"},
            )
    return redirect("review_submission", submission_id=submission.pk)


@login_required
def download_submission_file(request, file_id):
    submission_file = get_object_or_404(SubmissionFile.objects.select_related("submission__team__batch__department", "submission__milestone"), pk=file_id)
    team = submission_file.submission.team
    if request.user.role == User.Role.STUDENT:
        allowed = TeamMembership.objects.filter(team=team, student=request.user).exists()
    elif request.user.role == User.Role.COORDINATOR:
        allowed = team.batch.department_id in request.user.visible_departments().values_list("id", flat=True)
    elif request.user.role == User.Role.GUIDE:
        allowed = MilestoneReviewer.objects.filter(milestone=submission_file.submission.milestone, team=team, reviewer=request.user).exists()
    else:
        allowed = False
    if not allowed or request.user.university_id != team.batch.department.university_id:
        raise Http404
    try:
        stream = submission_file.file.open("rb")
    except FileNotFoundError:
        raise Http404
    return FileResponse(stream, as_attachment=True, filename=submission_file.original_name)


@login_required
def coordinator_milestone_marks(request, milestone_id):
    milestone = _owned_milestone(request, milestone_id)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    teams = Team.objects.filter(batch=milestone.batch).prefetch_related("memberships__student").order_by("name")
    rows = []
    for team in teams:
        submission = _latest_submission(team, milestone)
        review = Review.objects.filter(submission=submission).first() if submission else None
        team_rows = []
        if review:
            for member in team.memberships.all():
                marks = list(CriterionMark.objects.filter(review=review, student=member.student).select_related("criterion").order_by("criterion__position"))
                team_rows.append({"student": member.student, "marks": marks, "total": weighted_total(review, member.student, milestone)})
        rows.append({"team": team, "submission": submission, "review": review, "student_rows": team_rows})
    return render(request, "core/coordinator_milestone_marks.html", {"milestone": milestone, "rows": rows, "weight_total": rubric_weight_total(milestone)})


@login_required
def publish_milestone_marks(request, milestone_id):
    milestone = _owned_milestone(request, milestone_id)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    with transaction.atomic():
        locked = Milestone.objects.select_for_update().get(pk=milestone.pk)
        if locked.published_at:
            return render(request, "core/coordinator_milestone_marks.html", {"milestone": locked, "error": "Marks have already been published."}, status=400)
        if not locked.criteria.exists() or rubric_weight_total(locked) != Decimal("100.00"):
            return render(request, "core/coordinator_milestone_marks.html", {"milestone": locked, "error": "Rubric criteria weights must total exactly 100%."}, status=400)
        latest_submissions = []
        for team in Team.objects.filter(batch=locked.batch):
            latest = _latest_submission(team, locked)
            if latest:
                latest_submissions.append(latest)
        if not latest_submissions:
            return render(request, "core/coordinator_milestone_marks.html", {"milestone": locked, "error": "There are no submissions to publish."}, status=400)
        for submission in latest_submissions:
            if not MilestoneReviewer.objects.filter(milestone=locked, team=submission.team).exists():
                return render(request, "core/coordinator_milestone_marks.html", {"milestone": locked, "error": f"{submission.team.name} has no reviewer assigned."}, status=400)
            review = Review.objects.filter(submission=submission).first()
            if not review or not review_is_complete(review):
                return render(request, "core/coordinator_milestone_marks.html", {"milestone": locked, "error": f"{submission.team.name} has an incomplete review."}, status=400)
        locked.published_at = timezone.now()
        locked.published_by = request.user
        locked.save(update_fields=["published_at", "published_by"])
        AuditEvent.objects.create(university=locked.batch.department.university, actor=request.user, event_type="marks.published", object_type="milestone", object_id=locked.pk, details={"submission_count": len(latest_submissions)})
    return redirect("coordinator_milestone_marks", milestone_id=milestone.pk)


@login_required
def lock_milestone_marks(request, milestone_id):
    milestone = _owned_milestone(request, milestone_id)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    with transaction.atomic():
        locked = Milestone.objects.select_for_update().get(pk=milestone.pk)
        if not locked.published_at or locked.locked_at:
            return render(request, "core/coordinator_milestone_marks.html", {"milestone": locked, "error": "Publish marks before locking them; locked marks cannot be locked again."}, status=400)
        locked.locked_at = timezone.now()
        locked.locked_by = request.user
        locked.save(update_fields=["locked_at", "locked_by"])
        AuditEvent.objects.create(university=locked.batch.department.university, actor=request.user, event_type="marks.locked", object_type="milestone", object_id=locked.pk)
    return redirect("coordinator_milestone_marks", milestone_id=milestone.pk)


@login_required
def coordinator_change_mark(request, submission_id):
    if request.user.role != User.Role.COORDINATOR:
        raise Http404
    submission = get_object_or_404(Submission.objects.select_related("milestone", "team__batch__department"), pk=submission_id, team__batch__department__in=request.user.visible_departments())
    latest = _latest_submission(submission.team, submission.milestone)
    if not latest or latest.pk != submission.pk:
        raise Http404
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    try:
        student_id = int(request.POST.get("student_id", ""))
        criterion_id = int(request.POST.get("criterion_id", ""))
        score = Decimal(request.POST.get("score", ""))
    except (TypeError, ValueError, InvalidOperation):
        return render(request, "core/coordinator_milestone_marks.html", {"milestone": submission.milestone, "error": "Enter a valid student, criterion, and mark."}, status=400)
    reason = request.POST.get("reason", "").strip()
    with transaction.atomic():
        locked_milestone = Milestone.objects.select_for_update().get(pk=submission.milestone_id)
        mark = get_object_or_404(CriterionMark.objects.select_for_update().select_related("criterion", "student"), review__submission=submission, student_id=student_id, criterion_id=criterion_id)
        if not score.is_finite() or score < 0 or score > mark.criterion.max_marks:
            return render(request, "core/coordinator_milestone_marks.html", {"milestone": locked_milestone, "error": f"Mark must be from 0 to {mark.criterion.max_marks}."}, status=400)
        if (locked_milestone.published_at or locked_milestone.locked_at) and not reason:
            return render(request, "core/coordinator_milestone_marks.html", {"milestone": locked_milestone, "error": "A written reason is required to change published or locked marks."}, status=400)
        old_score = mark.score
        if old_score != score:
            mark.score = score
            mark.full_clean()
            mark.save(update_fields=["score", "updated_at"])
            AuditEvent.objects.create(
                university=submission.team.batch.department.university, actor=request.user,
                event_type="mark.changed", object_type="criterion_mark", object_id=mark.pk,
                details={"submission_id": submission.pk, "student_id": student_id, "criterion_id": criterion_id, "old_score": str(old_score), "new_score": str(score), "reason": reason or None},
            )
    return redirect("coordinator_milestone_marks", milestone_id=submission.milestone_id)


def _dashboard_action(user, team, status):
    if user.role == User.Role.STUDENT:
        if status.code == "submission_overdue":
            return "Open submission", reverse("milestone_submission", args=[team.pk, status.milestone_id])
        if status.code == "no_guide_assigned" and not status.milestone_id:
            return "Guide preferences", reverse("guide_preferences", args=[team.pk])
        topic_actions = {
            "no_topic_submitted": "Propose topic",
            "changes_requested": "Revise topic",
            "topic_awaiting_decision": "View proposal",
        }
        if status.code in topic_actions:
            return topic_actions[status.code], reverse("topic_proposal", args=[team.pk])
        return "View milestones", reverse("team_milestones", args=[team.pk])
    if user.role == User.Role.COORDINATOR:
        if status.milestone_id:
            if status.code == "no_guide_assigned":
                return "Assign reviewer", reverse("milestone_configure", args=[status.milestone_id])
            return "Review progress", reverse("coordinator_milestone_marks", args=[status.milestone_id])
        return "Topic and guide", reverse("guide_assignment", args=[team.pk])
    if user.pk in status.recipient_ids:
        if status.code == "topic_awaiting_decision":
            return "Review topic", reverse("topic_decision", args=[team.pk])
        if status.code == "review_overdue":
            submission = team.submissions.filter(milestone_id=status.milestone_id).order_by("-version").first()
            if submission:
                return "Review submission", reverse("review_submission", args=[submission.pk])
    return "Review queue", reverse("reviewer_submissions")


@login_required
def dashboard(request):
    user = request.user
    if user.role == User.Role.PLATFORM_ADMIN:
        return redirect("university_list")
    if user.role == User.Role.COORDINATOR:
        teams = Team.objects.filter(batch__department__in=user.visible_departments())
        batches = Batch.objects.filter(department__in=user.visible_departments()).select_related("department")
    elif user.role == User.Role.GUIDE:
        teams = Team.objects.filter(
            Q(guide_assignments__guide=user, guide_assignments__active=True)
            | Q(milestone_reviewer_assignments__reviewer=user),
            batch__department__university=user.university,
        ).distinct()
        batches = Batch.objects.filter(pk__in=teams.values_list("batch_id", flat=True)).select_related("department")
    elif user.role == User.Role.STUDENT:
        teams = Team.objects.filter(memberships__student=user, batch__department__university=user.university).distinct()
        batches = Batch.objects.filter(pk__in=teams.values_list("batch_id", flat=True)).select_related("department")
    else:
        raise Http404
    batch_filter = request.GET.get("batch", "")
    if batch_filter:
        try:
            teams = teams.filter(batch_id=int(batch_filter))
        except (TypeError, ValueError):
            teams = teams.none()
    status_filter = request.GET.get("status", "")
    actor_filter = request.GET.get("actor", "")
    rows = []
    now = timezone.now()
    for team in teams.select_related("batch", "batch__department").prefetch_related("memberships"):
        statuses = evaluate_team(team, now=now)
        if status_filter and not any(status.code == status_filter for status in statuses):
            continue
        if actor_filter and not any(status.actor == actor_filter for status in statuses):
            continue
        next_deadline = next((status.deadline for status in statuses if status.deadline), None)
        if next_deadline is None:
            upcoming = []
            for milestone in team.batch.milestones.filter(deadline__gt=now):
                if not Submission.objects.filter(team=team, milestone=milestone).exists():
                    upcoming.append(milestone.deadline)
            next_deadline = min(upcoming) if upcoming else None
        label, url = _dashboard_action(user, team, statuses[0])
        rows.append({"team": team, "statuses": statuses, "primary": statuses[0], "next_deadline": next_deadline,
                     "action_label": label, "action_url": url})
    rows.sort(key=lambda row: (row["primary"].priority, -row["primary"].days_waiting, row["team"].name))
    notifications = InAppNotification.objects.filter(recipient=user, read_at__isnull=True).select_related("reminder", "reminder__team")[:10]
    status_choices = [(code, code.replace("_", " ").title()) for code in STATUS_PRIORITY]
    context = {
        "rows": rows, "batches": batches.order_by("department__name", "name"), "status_choices": status_choices,
        "selected_batch": batch_filter, "selected_status": status_filter, "selected_actor": actor_filter,
        "notifications": notifications,
    }
    template = "core/dashboard_results.html" if request.headers.get("HX-Request") == "true" else "core/dashboard.html"
    response = render(request, template, context)
    patch_vary_headers(response, ["HX-Request"])
    return response


@login_required
def remind_team(request, team_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    team = get_object_or_404(Team.objects.select_related("batch__department__university"), pk=team_id)
    if request.user.role == User.Role.COORDINATOR:
        allowed = team.batch.department_id in request.user.visible_departments().values_list("id", flat=True)
    elif request.user.role == User.Role.GUIDE:
        allowed = (
            GuideAssignment.objects.filter(team=team, guide=request.user, active=True).exists()
            or MilestoneReviewer.objects.filter(team=team, reviewer=request.user).exists()
        )
    else:
        allowed = False
    if not allowed or request.user.university_id != team.batch.department.university_id:
        raise Http404
    primary = evaluate_team(team)[0]
    if primary.actor == "none":
        messages.error(request, "This team has no pending action to remind about.")
        return redirect("dashboard")
    recipients = list(User.objects.filter(pk__in=primary.recipient_ids, is_active=True).order_by("email"))
    if not recipients:
        messages.error(request, "No active user is assigned to the next action.")
        return redirect("dashboard")
    message = f"{team.name}: {primary.reason} Please take the next action."
    try:
        with transaction.atomic():
            reminder = Reminder.objects.create(
                team=team, sent_by=request.user, status_code=primary.code, message=message,
                sent_on=timezone.localdate(), recipient_emails=[recipient.email for recipient in recipients],
            )
            InAppNotification.objects.bulk_create([InAppNotification(reminder=reminder, recipient=recipient) for recipient in recipients])
    except IntegrityError:
        messages.error(request, "A reminder was already sent for this team today.")
        return redirect("dashboard")
    try:
        send_mail(f"Capstone action needed: {team.name}", message, None, [recipient.email for recipient in recipients], fail_silently=False)
    except Exception:
        logger.exception("Reminder email failed for team %s", team.pk)
        messages.warning(request, "The in-app reminder was created, but email delivery failed. Check the email configuration.")
    else:
        reminder.email_sent = True
        reminder.save(update_fields=["email_sent"])
        messages.success(request, "In-app and email reminders were sent.")
    return redirect("dashboard")


@login_required
def read_notification(request, notification_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    notification = get_object_or_404(InAppNotification, pk=notification_id, recipient=request.user)
    if not notification.read_at:
        notification.read_at = timezone.now()
        notification.save(update_fields=["read_at"])
    return redirect("dashboard")


@login_required
def export_milestone_marks(request, milestone_id):
    if request.user.role != User.Role.COORDINATOR:
        raise Http404
    milestone = _owned_milestone(request, milestone_id)
    if not milestone.published_at or not milestone.locked_at:
        return render(request, "core/coordinator_milestone_marks.html", {"milestone": milestone, "error": "Marks must be published and locked before export."}, status=400)
    headers = ["University", "Department", "Batch", "Milestone", "Team", "Student", "Email", "Roll number", "Criterion", "Score", "Criterion maximum", "Weight percent", "Weighted total", "Milestone maximum"]
    export_rows = []
    criteria = list(milestone.criteria.all())
    for team in Team.objects.filter(batch=milestone.batch).prefetch_related("memberships__student").order_by("name"):
        submission = _latest_submission(team, milestone)
        review = Review.objects.filter(submission=submission).first() if submission else None
        if not review:
            continue
        mark_map = {(mark.student_id, mark.criterion_id): mark for mark in CriterionMark.objects.filter(review=review).select_related("criterion")}
        for membership in team.memberships.all():
            total = weighted_total(review, membership.student, milestone)
            for criterion in criteria:
                mark = mark_map.get((membership.student_id, criterion.pk))
                if mark:
                    export_rows.append([
                        milestone.batch.department.university.name, milestone.batch.department.name,
                        milestone.batch.name, milestone.name, team.name, membership.student.name,
                        membership.student.email, membership.student.roll_number, criterion.name,
                        mark.score, criterion.max_marks, criterion.weight, total, milestone.maximum_marks,
                    ])
    response = HttpResponse(render_csv(headers, export_rows), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="marks-{milestone.pk}.csv"'
    return response


@login_required
def create_invite(request):
    if request.user.role != User.Role.COORDINATOR:
        raise Http404
    departments = request.user.visible_departments()
    batches = Batch.objects.filter(department__in=departments).select_related("department")
    issue = invitation_mail.mail_issue(request.user.university)
    def invitation_form(error=None, **extra):
        return render(request, "core/create_invite.html", {
            "departments": departments, "batches": batches, "issue": issue, "error": error, **extra,
        }, status=400 if error else 200)

    if request.method == "GET":
        return invitation_form()
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    email = request.POST.get("email", "").strip().lower()
    role = request.POST.get("role", "")
    department_id = request.POST.get("department", "")
    batch_id = request.POST.get("batch", "")
    valid_roles = {User.Role.GUIDE, User.Role.STUDENT, User.Role.COORDINATOR}
    send = request.POST.get("delivery") == "email"
    if send and issue:
        messages.error(request, issue)
        return redirect("invitation_settings")
    try:
        validate_email(email)
    except ValidationError:
        email = ""
    if not email or role not in valid_roles:
        return invitation_form("Email and a valid role are required.")
    if User.objects.filter(email__iexact=email).exists() or Invite.objects.filter(university=request.user.university, email__iexact=email, status=Invite.Status.OPEN).exists():
        return invitation_form("This email already has an account or open invite.")
    if role in {User.Role.STUDENT, User.Role.GUIDE}:
        if not batch_id:
            return invitation_form("Choose a batch for student or guide invites.")
        try:
            batch = get_object_or_404(batches, pk=int(batch_id))
        except (TypeError, ValueError):
            return invitation_form("Choose an accessible batch.")
        department = batch.department
    else:
        try:
            department = get_object_or_404(departments, pk=int(department_id))
        except (TypeError, ValueError):
            return invitation_form("Choose an accessible department.")
        batch = None
    invite, token = Invite.issue(university=request.user.university, email=email, role=role, created_by=request.user, department=department, batch=batch)
    if send:
        invitation_mail.queue(invite)
        messages.success(request, "Invitation queued for email delivery.")
        return redirect("invitation_history")
    return invitation_form(invite_url=request.build_absolute_uri(reverse("accept_invite", args=[token])), recipient=email)


def accept_invite(request, token):
    if request.method == "GET":
        invite = _find_usable_invite(token)
        return render(request, "core/accept_invite.html", {"invite": invite})
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    name = request.POST.get("name", "").strip()
    password = request.POST.get("password", "")
    with transaction.atomic():
        invite = get_object_or_404(Invite.objects.select_for_update().select_related("university"), token_hash=Invite.hash_token(token))
        if not invite.is_usable():
            raise Http404
        if not name or not password or User.objects.filter(email__iexact=invite.email).exists():
            return render(request, "core/accept_invite.html", {"invite": invite, "error": "Name and password are required; the email must not already have an account."}, status=400)
        try:
            validate_password(password)
        except ValidationError as exc:
            return render(request, "core/accept_invite.html", {"invite": invite, "error": "; ".join(exc.messages)}, status=400)
        user = User.objects.create_user(email=invite.email, password=password, name=name, role=invite.role, university=invite.university, department=invite.department, roll_number=invite.roll_number, is_active=True)
        if user.role == User.Role.COORDINATOR and invite.department_id:
            user.managed_departments.add(invite.department)
        if invite.batch_id:
            expected_role = BatchMembership.Role.STUDENT if user.role == User.Role.STUDENT else BatchMembership.Role.GUIDE
            if user.role not in {User.Role.STUDENT, User.Role.GUIDE} or invite.batch.department_id != invite.department_id:
                raise Http404
            BatchMembership.objects.create(batch=invite.batch, user=user, role=expected_role)
        invite.status = Invite.Status.USED
        invite.used_at = timezone.now()
        invite.save(update_fields=["status", "used_at"])
    login(request, user)
    return redirect("home")


def _find_usable_invite(token):
    invite = get_object_or_404(Invite.objects.select_related("university"), token_hash=Invite.hash_token(token))
    if not invite.is_usable():
        raise Http404
    return invite
