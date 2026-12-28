from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from .models import Department, Invite, University, User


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
def create_invite(request):
    if request.user.role != User.Role.COORDINATOR:
        raise Http404
    departments = request.user.visible_departments()
    if request.method == "GET":
        return render(request, "core/create_invite.html", {"departments": departments})
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    email = request.POST.get("email", "").strip().lower()
    role = request.POST.get("role", "")
    department_id = request.POST.get("department", "")
    valid_roles = {User.Role.GUIDE, User.Role.STUDENT, User.Role.COORDINATOR}
    if not email or role not in valid_roles or not department_id:
        return render(request, "core/create_invite.html", {"departments": departments, "error": "Email, role, and department are required."}, status=400)
    department = get_object_or_404(departments, pk=department_id)
    invite, token = Invite.issue(university=request.user.university, email=email, role=role, created_by=request.user, department=department)
    return render(request, "core/create_invite.html", {"departments": departments, "invite_url": request.build_absolute_uri(f"/invites/{token}/")})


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
        user = User.objects.create_user(email=invite.email, password=password, name=name, role=invite.role, university=invite.university, department=invite.department, is_active=True)
        if user.role == User.Role.COORDINATOR and invite.department_id:
            user.managed_departments.add(invite.department)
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
