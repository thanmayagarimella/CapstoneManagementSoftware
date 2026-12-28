import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.exceptions import ValidationError
from django.urls import reverse

from core.models import Batch, BatchMembership, Department, Invite, Team, TeamInvitation, TeamMembership, University, User


pytestmark = pytest.mark.django_db


def setup_coordinator(name="North", email="coord@example.edu"):
    university = University.objects.create(name=name, status=University.Status.APPROVED)
    coordinator = User.objects.create_user(email=email, password="StrongPass-1234!", name="Coordinator", role=User.Role.COORDINATOR, university=university)
    department = Department.objects.create(university=university, name="Computing")
    coordinator.managed_departments.add(department)
    batch = Batch.objects.create(department=department, name="2026", min_team_size=2, max_team_size=2)
    return university, coordinator, department, batch


def create_student(batch, email, roll):
    user = User.objects.create_user(email=email, password="StrongPass-1234!", name=email.split("@")[0], role=User.Role.STUDENT, university=batch.department.university, department=batch.department, roll_number=roll)
    BatchMembership.objects.create(batch=batch, user=user, role=BatchMembership.Role.STUDENT)
    return user


def test_batch_isolation_and_settings(client):
    university, coordinator, department, batch = setup_coordinator()
    _, other, other_department, other_batch = setup_coordinator("South", "other@example.edu")
    client.force_login(coordinator)
    response = client.get(reverse("coordinator_batch_teams", args=[other_batch.id]))
    assert response.status_code == 404
    assert other_batch.department.university_id != university.id
    assert batch.department_id == department.id
    assert other.department_id is None


def test_csv_import_preview_row_errors_then_imports_only_valid_invites(client):
    university, coordinator, _, batch = setup_coordinator()
    client.force_login(coordinator)
    content = (
        "name,email,role,roll_number\n"
        "Alice,alice@example.edu,student,R001\n"
        "Alice duplicate,alice@example.edu,student,R002\n"
        "Bad role,bad@example.edu,other,R003\n"
    ).encode()
    upload = SimpleUploadedFile("roster.csv", content, content_type="text/csv")
    response = client.post(reverse("roster_import", args=[batch.id]), {"file": upload})
    assert response.status_code == 200
    assert b"Email is duplicated in this file" in response.content
    key = response.context["preview_key"]
    response = client.post(reverse("confirm_roster_import", args=[batch.id]), {"preview_key": key})
    assert response.status_code == 200
    assert Invite.objects.filter(batch=batch, email="alice@example.edu", status=Invite.Status.OPEN).count() == 1
    assert Invite.objects.filter(batch=batch).count() == 1
    assert "invite_url" in response.context["rows"][0]
    assert response.context["rows"][1]["errors"]
    assert response.context["rows"][2]["errors"]
    assert not User.objects.filter(university=university).exclude(role=User.Role.COORDINATOR).exists()


def test_csv_preview_rejects_other_university_batch(client):
    _, coordinator, _, _ = setup_coordinator()
    _, _, _, foreign_batch = setup_coordinator("South", "other@example.edu")
    client.force_login(coordinator)
    response = client.post(reverse("roster_import", args=[foreign_batch.id]), {})
    assert response.status_code == 404


def test_csv_preview_rejects_email_with_open_invite_in_another_batch(client):
    university, coordinator, department, batch = setup_coordinator()
    other_batch = Batch.objects.create(department=department, name="2027")
    Invite.issue(university=university, email="already@example.edu", role=User.Role.STUDENT, created_by=coordinator, department=department, batch=batch)
    client.force_login(coordinator)
    content = b"name,email,role,roll_number\nStudent,already@example.edu,student,R100\n"
    response = client.post(reverse("roster_import", args=[other_batch.id]), {"file": SimpleUploadedFile("roster.csv", content, content_type="text/csv")})
    assert response.status_code == 200
    assert b"Email already has an account or open invite" in response.content


def test_batch_membership_rejects_a_different_department():
    university, _, _, batch = setup_coordinator()
    other_department = Department.objects.create(university=university, name="Physics")
    student = User.objects.create_user(email="student@example.edu", password="StrongPass-1234!", name="Student", role=User.Role.STUDENT, university=university, department=other_department, roll_number="R1")
    with pytest.raises(ValidationError):
        BatchMembership.objects.create(batch=batch, user=student, role=BatchMembership.Role.STUDENT)


def test_accepting_roster_invite_creates_user_and_batch_membership(client):
    _, coordinator, department, batch = setup_coordinator()
    invite, token = Invite.issue(university=batch.department.university, email="student@example.edu", role=User.Role.STUDENT, created_by=coordinator, department=department, batch=batch, roll_number="R100")
    response = client.post(reverse("accept_invite", args=[token]), {"name": "Student One", "password": "StrongPass-1234!"})
    student = User.objects.get(email="student@example.edu")
    assert response.status_code == 302
    assert BatchMembership.objects.get(batch=batch, user=student).role == BatchMembership.Role.STUDENT
    assert student.roll_number == "R100"
    invite.refresh_from_db()
    assert invite.status == Invite.Status.USED


def test_team_invite_acceptance_obeys_batch_max_and_one_team_rule(client):
    _, _, _, batch = setup_coordinator()
    first = create_student(batch, "first@example.edu", "R1")
    second = create_student(batch, "second@example.edu", "R2")
    third = create_student(batch, "third@example.edu", "R3")
    team = Team.objects.create(batch=batch, name="Team A", created_by=first)
    TeamMembership.objects.create(batch=batch, team=team, student=first)
    invite, token = TeamInvitation.issue(team=team, email=second.email, invited_by=first)
    client.force_login(second)
    response = client.post(reverse("accept_team_invite", args=[token]))
    assert response.status_code == 302
    assert TeamMembership.objects.filter(batch=batch, student=second).count() == 1
    extra, extra_token = TeamInvitation.issue(team=team, email=third.email, invited_by=first)
    client.force_login(third)
    response = client.post(reverse("accept_team_invite", args=[extra_token]))
    assert response.status_code == 400
    assert TeamMembership.objects.filter(batch=batch, student=third).count() == 0
    extra.refresh_from_db()
    assert extra.status == TeamInvitation.Status.OPEN


def test_student_cannot_join_two_teams_in_same_batch(client):
    _, _, _, batch = setup_coordinator()
    first = create_student(batch, "first@example.edu", "R1")
    second = create_student(batch, "second@example.edu", "R2")
    team_one = Team.objects.create(batch=batch, name="Team A", created_by=first)
    team_two = Team.objects.create(batch=batch, name="Team B", created_by=second)
    TeamMembership.objects.create(batch=batch, team=team_one, student=first)
    with pytest.raises(ValidationError):
        TeamMembership.objects.create(batch=batch, team=team_two, student=first)


def test_coordinator_can_place_only_unassigned_student_in_owned_batch(client):
    _, coordinator, _, batch = setup_coordinator()
    _, other_coordinator, _, other_batch = setup_coordinator("South", "other@example.edu")
    student = create_student(batch, "student@example.edu", "R1")
    team = Team.objects.create(batch=batch, name="Team A", created_by=student)
    client.force_login(other_coordinator)
    response = client.post(reverse("place_student", args=[other_batch.id, team.id, student.id]))
    assert response.status_code == 404
    client.force_login(coordinator)
    response = client.post(reverse("place_student", args=[batch.id, team.id, student.id]))
    assert response.status_code == 302
    assert TeamMembership.objects.get(batch=batch, student=student).team_id == team.id
