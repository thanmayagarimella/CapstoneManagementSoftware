from datetime import timedelta
from decimal import Decimal

import pytest
from django.core import mail
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from core.csv_export import safe_csv_cell
from core.models import Batch, BatchMembership, CriterionMark, Department, InAppNotification, Milestone, Reminder, Review, RubricCriterion, Submission, Team, TeamMembership, University, User


pytestmark = pytest.mark.django_db


def make_dashboard_team(name="Dash University"):
    university = University.objects.create(name=name, status=University.Status.APPROVED)
    department = Department.objects.create(university=university, name="Computing")
    coordinator = User.objects.create_user(email=f"coord-{name[:2].lower()}@example.edu", password="StrongPass-1234!", name="Coordinator", role=User.Role.COORDINATOR, university=university)
    coordinator.managed_departments.add(department)
    batch = Batch.objects.create(department=department, name="2026", min_team_size=1, max_team_size=5)
    student = User.objects.create_user(email=f"student-{name[:2].lower()}@example.edu", password="StrongPass-1234!", name="Student", role=User.Role.STUDENT, university=university, department=department, roll_number=f"{name[:2]}001")
    BatchMembership.objects.create(batch=batch, user=student, role=BatchMembership.Role.STUDENT)
    team = Team.objects.create(batch=batch, name=f"Team {name.split()[0]}", created_by=student)
    TeamMembership.objects.create(batch=batch, team=team, student=student)
    return university, department, coordinator, batch, student, team


def test_dashboard_scopes_filters_and_lists_status_reason_wait_and_actor(client):
    _, _, coordinator, _, _, team = make_dashboard_team()
    _, _, _, _, _, foreign_team = make_dashboard_team("South University")
    client.force_login(coordinator)
    response = client.get(reverse("dashboard"))
    assert response.status_code == 200
    assert b"No topic submitted" in response.content
    assert b"The team has not submitted a topic proposal" in response.content
    assert team.name.encode() in response.content
    assert foreign_team.name.encode() not in response.content
    filtered = client.get(reverse("dashboard"), {"status": "no_topic_submitted", "actor": "students"})
    assert filtered.status_code == 200
    assert team.name.encode() in filtered.content
    empty = client.get(reverse("dashboard"), {"status": "review_overdue"})
    assert b"No teams match" in empty.content


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_one_click_reminder_creates_in_app_and_email_once_per_team_day(client):
    _, _, coordinator, _, student, team = make_dashboard_team()
    client.force_login(coordinator)
    response = client.post(reverse("remind_team", args=[team.id]))
    assert response.status_code == 302
    reminder = Reminder.objects.get(team=team)
    assert reminder.status_code == "no_topic_submitted"
    assert reminder.email_sent is True
    assert reminder.recipient_emails == [student.email]
    assert InAppNotification.objects.filter(reminder=reminder, recipient=student, read_at__isnull=True).exists()
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == [student.email]
    client.post(reverse("remind_team", args=[team.id]))
    assert Reminder.objects.filter(team=team).count() == 1
    assert len(mail.outbox) == 1


def test_notification_can_only_be_marked_read_by_its_recipient(client):
    _, _, coordinator, _, student, team = make_dashboard_team()
    reminder = Reminder.objects.create(team=team, sent_by=coordinator, status_code="no_topic_submitted", message="Submit topic", sent_on=timezone.localdate())
    notification = InAppNotification.objects.create(reminder=reminder, recipient=student)
    _, _, other_coordinator, _, _, _ = make_dashboard_team("South University")
    client.force_login(other_coordinator)
    assert client.post(reverse("read_notification", args=[notification.id])).status_code == 404
    client.force_login(student)
    assert client.post(reverse("read_notification", args=[notification.id])).status_code == 302
    notification.refresh_from_db()
    assert notification.read_at is not None


def test_csv_formula_cells_are_neutralized():
    assert safe_csv_cell("=1+1") == "'=1+1"
    assert safe_csv_cell("  +cmd|' /C calc'!A0") == "'  +cmd|' /C calc'!A0"
    assert safe_csv_cell("ordinary text") == "ordinary text"
    assert safe_csv_cell(Decimal("12.50")) == "12.50"


def test_export_requires_locked_marks_and_is_tenant_scoped(client):
    university, department, coordinator, batch, student, team = make_dashboard_team("Export University")
    milestone = Milestone.objects.create(batch=batch, name="Final", deadline=timezone.now() + timedelta(days=1), maximum_marks=Decimal("100"), created_by=coordinator)
    criterion = RubricCriterion.objects.create(milestone=milestone, name="Quality", max_marks=Decimal("10"), weight=Decimal("100"))
    submission = Submission.objects.create(team=team, milestone=milestone, version=1)
    reviewer = User.objects.create_user(email="reviewer-export@example.edu", password="StrongPass-1234!", name="Reviewer", role=User.Role.GUIDE, university=university, department=department)
    review = Review.objects.create(submission=submission, reviewer=reviewer, feedback="Good work")
    CriterionMark.objects.create(review=review, student=student, criterion=criterion, score=Decimal("9.50"))
    client.force_login(coordinator)
    url = reverse("export_milestone_marks", args=[milestone.id])
    assert client.get(url).status_code == 400
    milestone.published_at = timezone.now()
    milestone.published_by = coordinator
    milestone.locked_at = timezone.now()
    milestone.locked_by = coordinator
    milestone.save(update_fields=["published_at", "published_by", "locked_at", "locked_by"])
    response = client.get(url)
    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/csv")
    csv_text = response.content.decode("utf-8")
    assert "Quality" in csv_text
    assert "9.50" in csv_text
    assert "95.00" in csv_text
    assert university.name in csv_text
    _, _, foreign_coordinator, _, _, _ = make_dashboard_team("Foreign University")
    client.force_login(foreign_coordinator)
    assert client.get(url).status_code == 404
