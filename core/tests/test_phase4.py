from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from core.models import AuditEvent, Batch, BatchMembership, CriterionMark, Department, Milestone, MilestoneFileRequirement, MilestoneReviewer, Review, RubricCriterion, Submission, SubmissionFile, Team, TeamMembership, University, User
from core.services import weighted_total


pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def use_temporary_private_upload_root(settings, tmp_path):
    settings.PRIVATE_UPLOAD_ROOT = tmp_path / "private"


def setup_milestone_cycle(*, name="North University", late_policy=Batch.LatePolicy.ACCEPT_FLAG, deadline=None, with_two_students=True):
    slug = name.split()[0].lower()
    university = University.objects.create(name=name, status=University.Status.APPROVED)
    department = Department.objects.create(university=university, name="Computing")
    coordinator = User.objects.create_user(email=f"coordinator-{slug}@example.edu", password="StrongPass-1234!", name="Coordinator", role=User.Role.COORDINATOR, university=university)
    coordinator.managed_departments.add(department)
    batch = Batch.objects.create(department=department, name="2026", min_team_size=1, max_team_size=5, late_policy=late_policy)
    first = User.objects.create_user(email=f"first-{slug}@example.edu", password="StrongPass-1234!", name="First Student", role=User.Role.STUDENT, university=university, department=department, roll_number=f"{slug}-001")
    BatchMembership.objects.create(batch=batch, user=first, role=BatchMembership.Role.STUDENT)
    students = [first]
    if with_two_students:
        second = User.objects.create_user(email=f"second-{slug}@example.edu", password="StrongPass-1234!", name="Second Student", role=User.Role.STUDENT, university=university, department=department, roll_number=f"{slug}-002")
        BatchMembership.objects.create(batch=batch, user=second, role=BatchMembership.Role.STUDENT)
        students.append(second)
    guide = User.objects.create_user(email=f"guide-{slug}@example.edu", password="StrongPass-1234!", name="Guide Reviewer", role=User.Role.GUIDE, university=university, department=department)
    BatchMembership.objects.create(batch=batch, user=guide, role=BatchMembership.Role.GUIDE)
    team = Team.objects.create(batch=batch, name="Team A", created_by=first)
    for student in students:
        TeamMembership.objects.create(batch=batch, team=team, student=student)
    milestone = Milestone.objects.create(batch=batch, name="Design Review", deadline=deadline or timezone.now() + timedelta(days=2), maximum_marks=Decimal("100.00"), created_by=coordinator)
    requirement = MilestoneFileRequirement.objects.create(milestone=milestone, name="Report", allowed_extensions=["pdf"], max_size_bytes=1024 * 1024, required=True)
    criterion_a = RubricCriterion.objects.create(milestone=milestone, name="Analysis", max_marks=Decimal("10"), weight=Decimal("40"), position=1)
    criterion_b = RubricCriterion.objects.create(milestone=milestone, name="Validation", max_marks=Decimal("10"), weight=Decimal("60"), position=2)
    assignment = MilestoneReviewer.objects.create(milestone=milestone, team=team, reviewer=guide, assigned_by=coordinator)
    return university, coordinator, batch, team, students, guide, milestone, requirement, [criterion_a, criterion_b], assignment


def submit_pdf(client, team, milestone, requirement, content=b"%PDF-1.4\nValid enough for this test\n"):
    upload = SimpleUploadedFile("report.pdf", content, content_type="application/pdf")
    return client.post(reverse("milestone_submission", args=[team.id, milestone.id]), {f"requirement_{requirement.id}": upload})


def test_submission_versions_keep_prior_file_and_late_flag(client):
    _, _, _, team, students, _, milestone, requirement, _, _ = setup_milestone_cycle()
    client.force_login(students[0])
    response = submit_pdf(client, team, milestone, requirement)
    assert response.status_code == 302
    first_submission = Submission.objects.get(team=team, milestone=milestone, version=1)
    first_file = SubmissionFile.objects.get(submission=first_submission)
    first_path = first_file.file.name
    response = submit_pdf(client, team, milestone, requirement, b"%PDF-1.7\nRevised version\n")
    assert response.status_code == 302
    assert Submission.objects.filter(team=team, milestone=milestone).count() == 2
    assert SubmissionFile.objects.filter(submission=first_submission).get().file.name == first_path
    assert Submission.objects.get(team=team, milestone=milestone, version=2).is_late is False


@pytest.mark.django_db(transaction=True)
def test_private_file_download_requires_team_or_assigned_reviewer_permission(client):
    university, coordinator, _, team, students, guide, milestone, requirement, _, _ = setup_milestone_cycle()
    client.force_login(students[0])
    submit_pdf(client, team, milestone, requirement)
    file_row = SubmissionFile.objects.get()
    assert file_row.file.storage.path(file_row.file.name).startswith(str(file_row.file.storage.location))
    with pytest.raises(ValueError):
        file_row.file.url
    response = client.get(reverse("download_submission_file", args=[file_row.id]))
    assert response.status_code == 200
    response.close()
    client.force_login(guide)
    response = client.get(reverse("download_submission_file", args=[file_row.id]))
    assert response.status_code == 200
    response.close()
    outsider = User.objects.create_user(email="outsider@example.edu", password="StrongPass-1234!", name="Outsider", role=User.Role.STUDENT, university=university, department=team.batch.department, roll_number="N099")
    client.force_login(outsider)
    assert client.get(reverse("download_submission_file", args=[file_row.id])).status_code == 404
    foreign_university = University.objects.create(name="South University", status=University.Status.APPROVED)
    foreign_department = Department.objects.create(university=foreign_university, name="Physics")
    foreign_user = User.objects.create_user(email="foreign@example.edu", password="StrongPass-1234!", name="Foreign Student", role=User.Role.STUDENT, university=foreign_university, department=foreign_department, roll_number="S001")
    client.force_login(foreign_user)
    assert client.get(reverse("download_submission_file", args=[file_row.id])).status_code == 404
    assert coordinator.university_id == university.id


def test_invalid_file_signature_and_size_do_not_create_submission(client):
    _, _, _, team, students, _, milestone, requirement, _, _ = setup_milestone_cycle(with_two_students=False)
    client.force_login(students[0])
    response = client.post(reverse("milestone_submission", args=[team.id, milestone.id]), {})
    assert response.status_code == 400
    assert not Submission.objects.filter(team=team, milestone=milestone).exists()
    response = submit_pdf(client, team, milestone, requirement, b"<html>fake pdf</html>")
    assert response.status_code == 400
    assert not Submission.objects.filter(team=team, milestone=milestone).exists()
    requirement.max_size_bytes = 10
    requirement.save(update_fields=["max_size_bytes"])
    response = submit_pdf(client, team, milestone, requirement, b"%PDF-1.4\nThis is over the configured size\n")
    assert response.status_code == 400
    assert not Submission.objects.filter(team=team, milestone=milestone).exists()


def test_late_policy_accepts_and_flags_or_rejects(client):
    past = timezone.now() - timedelta(minutes=1)
    _, _, batch, team, students, _, milestone, requirement, _, _ = setup_milestone_cycle(deadline=past)
    client.force_login(students[0])
    response = submit_pdf(client, team, milestone, requirement)
    assert response.status_code == 302
    assert Submission.objects.get(team=team, milestone=milestone).is_late is True
    batch.late_policy = Batch.LatePolicy.REJECT
    batch.save(update_fields=["late_policy"])
    response = submit_pdf(client, team, milestone, requirement)
    assert response.status_code == 400
    assert Submission.objects.filter(team=team, milestone=milestone).count() == 1


def test_weighted_marks_are_per_student_published_then_locked(client):
    university, coordinator, _, team, students, guide, milestone, requirement, criteria, _ = setup_milestone_cycle()
    client.force_login(students[0])
    submit_pdf(client, team, milestone, requirement)
    submission = Submission.objects.get(team=team, milestone=milestone)
    form = {
        "feedback": "Good work. Clarify the test method in the next milestone.",
        f"mark_{students[0].id}_{criteria[0].id}": "8",
        f"mark_{students[0].id}_{criteria[1].id}": "9",
        f"mark_{students[1].id}_{criteria[0].id}": "5",
        f"mark_{students[1].id}_{criteria[1].id}": "10",
    }
    client.force_login(guide)
    response = client.post(reverse("review_submission", args=[submission.id]), form)
    assert response.status_code == 302
    review = Review.objects.get(submission=submission)
    assert weighted_total(review, students[0], milestone) == Decimal("86.00")
    assert weighted_total(review, students[1], milestone) == Decimal("80.00")
    assert CriterionMark.objects.filter(review=review).count() == 4
    client.force_login(students[0])
    response = client.get(reverse("milestone_submission", args=[team.id, milestone.id]))
    assert b"Your published marks" not in response.content
    client.force_login(coordinator)
    assert client.post(reverse("publish_milestone_marks", args=[milestone.id])).status_code == 302
    milestone.refresh_from_db()
    assert milestone.published_at is not None
    client.force_login(students[0])
    response = client.get(reverse("milestone_submission", args=[team.id, milestone.id]))
    assert b"86.00" in response.content
    assert b"Good work" in response.content
    assert b"5.00" not in response.content
    client.force_login(coordinator)
    assert client.post(reverse("lock_milestone_marks", args=[milestone.id])).status_code == 302
    mark = CriterionMark.objects.get(review=review, student=students[0], criterion=criteria[0])
    no_reason = client.post(reverse("coordinator_change_mark", args=[submission.id]), {"student_id": students[0].id, "criterion_id": criteria[0].id, "score": "7"})
    assert no_reason.status_code == 400
    changed = client.post(reverse("coordinator_change_mark", args=[submission.id]), {"student_id": students[0].id, "criterion_id": criteria[0].id, "score": "7", "reason": "Corrected after checking the submitted rubric sheet."})
    assert changed.status_code == 302
    mark.refresh_from_db()
    assert mark.score == Decimal("7.00")
    event = AuditEvent.objects.filter(event_type="mark.changed", object_id=mark.id).order_by("-id").first()
    assert event.actor_id == coordinator.id
    assert event.details["reason"] == "Corrected after checking the submitted rubric sheet."
    assert event.university_id == university.id


def test_review_requires_all_student_criterion_marks(client):
    _, coordinator, _, team, students, guide, milestone, requirement, criteria, _ = setup_milestone_cycle()
    client.force_login(students[0])
    submit_pdf(client, team, milestone, requirement)
    submission = Submission.objects.get(team=team, milestone=milestone)
    client.force_login(guide)
    response = client.post(reverse("review_submission", args=[submission.id]), {
        "feedback": "Incomplete.", f"mark_{students[0].id}_{criteria[0].id}": "8",
    })
    assert response.status_code == 400
    assert not Review.objects.filter(submission=submission).exists()

    client.force_login(coordinator)
    assert client.post(reverse("publish_milestone_marks", args=[milestone.id])).status_code == 400


def test_deadline_change_is_audited_and_foreign_coordinator_gets_404(client):
    university, coordinator, _, _, _, _, milestone, _, _, _ = setup_milestone_cycle()
    _, other_coordinator, _, _, _, _, _, _, _, _ = setup_milestone_cycle(name="South University")
    client.force_login(other_coordinator)
    response = client.post(reverse("change_milestone_deadline", args=[milestone.id]), {"deadline": "2027-01-01T12:00"})
    assert response.status_code == 404
    client.force_login(coordinator)
    response = client.post(reverse("change_milestone_deadline", args=[milestone.id]), {"deadline": "2027-01-01T12:00"})
    assert response.status_code == 302
    event = AuditEvent.objects.get(event_type="milestone.deadline_changed", object_id=milestone.id)
    assert event.university_id == university.id
    assert event.details["old_deadline"]
    assert event.details["new_deadline"].startswith("2027-01-01")
