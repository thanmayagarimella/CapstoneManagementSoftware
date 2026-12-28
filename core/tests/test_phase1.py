from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import Department, Invite, University, User


pytestmark = pytest.mark.django_db


def make_university(name, email):
    university = University.objects.create(name=name, status=University.Status.APPROVED)
    user = User.objects.create_user(email=email, password="A-long-demo-password-938!", name="Coordinator", role=User.Role.COORDINATOR, university=university)
    return university, user


def test_university_registration_waits_for_platform_approval(client):
    response = client.post(reverse("register_university"), {
        "university_name": "North University", "name": "Riya Rao", "email": "riya@example.edu", "password": "A-long-demo-password-938!",
    })
    university = University.objects.get(name="North University")
    coordinator = User.objects.get(email="riya@example.edu")
    assert response.status_code == 302
    assert university.status == University.Status.PENDING
    assert coordinator.is_active is False


def test_platform_approval_activates_coordinator(client):
    university, coordinator = make_university("North University", "riya@example.edu")
    university.status = University.Status.PENDING
    university.save(update_fields=["status"])
    coordinator.is_active = False
    coordinator.save(update_fields=["is_active"])
    admin = User.objects.create_superuser(email="platform@example.edu", password="A-long-demo-password-938!", name="Platform Admin")
    client.force_login(admin)
    response = client.post(reverse("approve_university", args=[university.pk]))
    coordinator.refresh_from_db()
    university.refresh_from_db()
    assert response.status_code == 302
    assert university.status == University.Status.APPROVED
    assert coordinator.is_active is True


def test_coordinator_sees_only_assigned_departments(client):
    university_a, coordinator_a = make_university("North University", "a@example.edu")
    university_b, _ = make_university("South University", "b@example.edu")
    own = Department.objects.create(university=university_a, name="Computing")
    other = Department.objects.create(university=university_b, name="Physics")
    coordinator_a.managed_departments.add(own)
    client.force_login(coordinator_a)
    response = client.get(reverse("department_list"))
    assert response.status_code == 200
    assert b"Computing" in response.content
    assert b"Physics" not in response.content
    assert list(coordinator_a.visible_departments()) == [own]
    assert other.university_id != coordinator_a.university_id


def test_other_university_cannot_approve_registration(client):
    university, _ = make_university("North University", "a@example.edu")
    _, coordinator = make_university("South University", "b@example.edu")
    client.force_login(coordinator)
    response = client.post(reverse("approve_university", args=[university.pk]))
    assert response.status_code == 404
    university.refresh_from_db()
    assert university.status == University.Status.APPROVED


def test_invite_token_is_hashed_expires_and_creates_scoped_user(client):
    university, coordinator = make_university("North University", "a@example.edu")
    department = Department.objects.create(university=university, name="Computing")
    invite, token = Invite.issue(university=university, email="student@example.edu", role=User.Role.STUDENT, created_by=coordinator, department=department)
    assert token not in invite.token_hash
    assert invite.is_usable()
    response = client.post(reverse("accept_invite", args=[token]), {"name": "Sam Student", "password": "A-long-demo-password-938!"})
    invite.refresh_from_db()
    student = User.objects.get(email="student@example.edu")
    assert response.status_code == 302
    assert invite.status == Invite.Status.USED
    assert student.university_id == university.id
    assert student.department_id == department.id
    assert student.check_password("A-long-demo-password-938!")


def test_expired_invite_returns_404(client):
    university, coordinator = make_university("North University", "a@example.edu")
    invite, token = Invite.issue(university=university, email="student@example.edu", role=User.Role.STUDENT, created_by=coordinator)
    invite.expires_at = timezone.now() - timedelta(seconds=1)
    invite.save(update_fields=["expires_at"])
    assert client.get(reverse("accept_invite", args=[token])).status_code == 404


def test_department_post_is_owned_by_authenticated_coordinator(client):
    university, _ = make_university("North University", "a@example.edu")
    other_university, other = make_university("South University", "b@example.edu")
    client.force_login(other)
    response = client.post(reverse("department_list"), {"name": "New department"})
    assert response.status_code == 302
    department = Department.objects.get(name="New department")
    assert department.university_id == other_university.id
    assert department.university_id != university.id
