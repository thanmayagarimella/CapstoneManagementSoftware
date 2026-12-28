from datetime import timedelta
import pytest
from django.utils import timezone

from core.models import Batch, BatchMembership, Department, GuideAssignment, Milestone, MilestoneReviewer, Review, Submission, Team, TeamMembership, TopicDecision, TopicProposal, University, User
from core.status_rules import evaluate_team


pytestmark = pytest.mark.django_db


def make_team(*, minimum=1, review_limit=2, name="Status University"):
    university = University.objects.create(name=name, status=University.Status.APPROVED)
    department = Department.objects.create(university=university, name="Computing")
    coordinator = User.objects.create_user(email=f"coord-{name[:2].lower()}@example.edu", password="StrongPass-1234!", name="Coordinator", role=User.Role.COORDINATOR, university=university)
    coordinator.managed_departments.add(department)
    batch = Batch.objects.create(department=department, name="2026", min_team_size=minimum, max_team_size=5, review_time_limit_days=review_limit)
    student = User.objects.create_user(email=f"student-{name[:2].lower()}@example.edu", password="StrongPass-1234!", name="Student", role=User.Role.STUDENT, university=university, department=department, roll_number=f"{name[:2]}001")
    BatchMembership.objects.create(batch=batch, user=student, role=BatchMembership.Role.STUDENT)
    team = Team.objects.create(batch=batch, name="Team A", created_by=student)
    TeamMembership.objects.create(batch=batch, team=team, student=student)
    guide = User.objects.create_user(email=f"guide-{name[:2].lower()}@example.edu", password="StrongPass-1234!", name="Guide", role=User.Role.GUIDE, university=university, department=department)
    BatchMembership.objects.create(batch=batch, user=guide, role=BatchMembership.Role.GUIDE)
    return coordinator, batch, team, student, guide


def test_team_incomplete_and_no_topic_statuses_are_both_reported():
    _, batch, team, student, _ = make_team(minimum=2)
    statuses = evaluate_team(team, now=team.created_at + timedelta(days=3, hours=1))
    assert [status.code for status in statuses] == ["no_topic_submitted", "team_incomplete"]
    assert all(status.actor == "students" for status in statuses)
    assert statuses[0].days_waiting == 3
    Milestone.objects.create(batch=batch, name="Past milestone", deadline=timezone.now() - timedelta(days=2), created_by=student)
    statuses = evaluate_team(team)
    assert [status.code for status in statuses] == ["submission_overdue", "no_topic_submitted", "team_incomplete"]


def test_no_guide_assigned_and_topic_awaiting_guide_statuses():
    coordinator, _, team, student, guide = make_team(name="North One")
    proposal = TopicProposal.objects.create(team=team, version=1, title="Topic", abstract="Abstract")
    statuses = evaluate_team(team)
    assert statuses[0].code == "no_guide_assigned"
    assert statuses[0].actor == "coordinator"
    assert coordinator.id in statuses[0].recipient_ids
    GuideAssignment.objects.create(team=team, guide=guide, assigned_by=coordinator)
    statuses = evaluate_team(team)
    assert statuses[0].code == "topic_awaiting_decision"
    assert statuses[0].actor == "guide"
    assert statuses[0].recipient_ids == (guide.id,)
    assert proposal.team_id == team.id
    assert student.university_id == coordinator.university_id


def test_changes_requested_status_points_to_students_and_uses_decision_wait_time():
    _, _, team, student, guide = make_team(name="North Two")
    proposal = TopicProposal.objects.create(team=team, version=1, title="Topic", abstract="Abstract", status=TopicProposal.Status.CHANGES_REQUESTED)
    decision = TopicDecision.objects.create(proposal=proposal, guide=guide, decision=TopicDecision.Decision.CHANGES_REQUESTED, comment="Add validation details.")
    decision.created_at = timezone.now() - timedelta(days=4)
    decision.save(update_fields=["created_at"])
    status = evaluate_team(team)[0]
    assert status.code == "changes_requested"
    assert status.actor == "students"
    assert status.days_waiting >= 4
    assert status.recipient_ids == (student.id,)


def test_submission_overdue_status_uses_deadline_and_waiting_days():
    _, batch, team, student, _ = make_team(name="North Three")
    deadline = timezone.now() - timedelta(days=5)
    Milestone.objects.create(batch=batch, name="Submission", deadline=deadline, created_by=student)
    status = next(item for item in evaluate_team(team) if item.code == "submission_overdue")
    assert status.actor == "students"
    assert status.days_waiting >= 4
    assert status.deadline == deadline


def test_review_overdue_status_targets_assigned_reviewer():
    coordinator, batch, team, student, guide = make_team(review_limit=1, name="North Four")
    milestone = Milestone.objects.create(batch=batch, name="Review", deadline=timezone.now() + timedelta(days=10), created_by=coordinator)
    submission = Submission.objects.create(team=team, milestone=milestone, version=1)
    submission.submitted_at = timezone.now() - timedelta(days=4)
    submission.save(update_fields=["submitted_at"])
    MilestoneReviewer.objects.create(milestone=milestone, team=team, reviewer=guide, assigned_by=coordinator)
    status = next(item for item in evaluate_team(team) if item.code == "review_overdue")
    assert status.actor == "reviewer"
    assert status.recipient_ids == (guide.id,)
    assert status.days_waiting >= 2
    assert not Review.objects.filter(submission=submission).exists()


def test_missing_milestone_reviewer_routes_overdue_review_to_coordinator():
    coordinator, batch, team, student, _ = make_team(review_limit=1, name="North Five")
    milestone = Milestone.objects.create(batch=batch, name="Review", deadline=timezone.now() + timedelta(days=10), created_by=coordinator)
    submission = Submission.objects.create(team=team, milestone=milestone, version=1)
    submission.submitted_at = timezone.now() - timedelta(days=4)
    submission.save(update_fields=["submitted_at"])
    status = next(item for item in evaluate_team(team) if item.code == "no_guide_assigned")
    assert status.actor == "coordinator"
    assert coordinator.id in status.recipient_ids
    assert student.id not in status.recipient_ids


def test_on_track_status_and_urgent_status_order():
    coordinator, batch, team, student, guide = make_team(minimum=2, name="North Six")
    TopicProposal.objects.create(team=team, version=1, title="Topic", abstract="Abstract", status=TopicProposal.Status.APPROVED)
    GuideAssignment.objects.create(team=team, guide=guide, assigned_by=coordinator)
    # The approved topic has no waiting decision; adding another member resolves team size.
    second = User.objects.create_user(email="second-six@example.edu", password="StrongPass-1234!", name="Second", role=User.Role.STUDENT, university=student.university, department=student.department, roll_number="SIX002")
    BatchMembership.objects.create(batch=batch, user=second, role=BatchMembership.Role.STUDENT)
    TeamMembership.objects.create(batch=batch, team=team, student=second)
    future = Milestone.objects.create(batch=batch, name="Future", deadline=timezone.now() + timedelta(days=2), created_by=student)
    assert evaluate_team(team)[0].code == "on_track"
    past = Milestone.objects.create(batch=batch, name="Past", deadline=timezone.now() - timedelta(days=2), created_by=student)
    statuses = evaluate_team(team)
    assert statuses[0].code == "submission_overdue"
    assert any(status.code == "on_track" for status in statuses) is False
    assert future.id != past.id
