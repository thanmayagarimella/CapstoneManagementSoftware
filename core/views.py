from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from .models import Batch, BatchMembership, Department, Invite, Team, TeamInvitation, TeamMembership, University, User
from .services import preview_roster_csv


def login_view(request):
    if request.method == "GET":
        return render(request, "core/login.html")
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    user = authenticate(request, username=request.POST.get("email", "").strip().lower(), password=request.POST.get("password", ""))
    if user is None or (user.role != User.Role.PLATFORM_ADMIN and user.university.status != University.Status.APPROVED):
        messages.error(request, "Invalid credentials or university not yet approved.")
        return render(request, "core/login.html", status=400)
    login(request, user)
    return redirect("home")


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
    return redirect("department_list")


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
        return render(request, "core/roster_import.html", {"batch": batch, "error": "Choose a CSV file."}, status=400)
    rows, error = preview_roster_csv(upload, batch)
    if error:
        return render(request, "core/roster_import.html", {"batch": batch, "error": error}, status=400)
    import secrets
    key = secrets.token_urlsafe(24)
    request.session[f"roster_preview_{key}"] = {
        "batch_id": batch.pk, "user_id": request.user.pk, "created_at": timezone.now().timestamp(), "rows": rows,
    }
    return render(request, "core/roster_preview.html", {"batch": batch, "rows": rows, "preview_key": key})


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
                _, token = Invite.issue(
                    university=batch.department.university, email=row["email"], role=row["role"],
                    created_by=request.user, department=batch.department, batch=batch, roll_number=row["roll_number"],
                )
                invite_url = request.build_absolute_uri(f"/invites/{token}/")
            except IntegrityError:
                errors.append("A duplicate account or invite was created while this import was being confirmed.")
        results.append({**row, "errors": errors, "invite_url": invite_url})
    request.session.pop(session_key, None)
    return render(request, "core/roster_results.html", {"batch": batch, "rows": results})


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
def create_invite(request):
    if request.user.role != User.Role.COORDINATOR:
        raise Http404
    departments = request.user.visible_departments()
    batches = Batch.objects.filter(department__in=departments).select_related("department")
    if request.method == "GET":
        return render(request, "core/create_invite.html", {"departments": departments, "batches": batches})
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    email = request.POST.get("email", "").strip().lower()
    role = request.POST.get("role", "")
    department_id = request.POST.get("department", "")
    batch_id = request.POST.get("batch", "")
    valid_roles = {User.Role.GUIDE, User.Role.STUDENT, User.Role.COORDINATOR}
    if not email or role not in valid_roles:
        return render(request, "core/create_invite.html", {"departments": departments, "batches": batches, "error": "Email and a valid role are required."}, status=400)
    if User.objects.filter(email__iexact=email).exists() or Invite.objects.filter(university=request.user.university, email__iexact=email, status=Invite.Status.OPEN).exists():
        return render(request, "core/create_invite.html", {"departments": departments, "batches": batches, "error": "This email already has an account or open invite."}, status=400)
    if role in {User.Role.STUDENT, User.Role.GUIDE}:
        if not batch_id:
            return render(request, "core/create_invite.html", {"departments": departments, "batches": batches, "error": "Choose a batch for student or guide invites."}, status=400)
        batch = get_object_or_404(batches, pk=batch_id)
        department = batch.department
    else:
        try:
            department = get_object_or_404(departments, pk=int(department_id))
        except (TypeError, ValueError):
            return render(request, "core/create_invite.html", {"departments": departments, "batches": batches, "error": "Choose an accessible department."}, status=400)
        batch = None
    invite, token = Invite.issue(university=request.user.university, email=email, role=role, created_by=request.user, department=department, batch=batch)
    return render(request, "core/create_invite.html", {"departments": departments, "batches": batches, "invite_url": request.build_absolute_uri(f"/invites/{token}/")})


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
