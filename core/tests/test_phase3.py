import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from core.models import AuditEvent, Batch, BatchMembership, Department, GuideAssignment, GuidePreference, Team, TeamMembership, TopicDecision, TopicProposal, University, User


pytestmark = pytest.mark.django_db


def setup_cycle(name="North", coordinator_email="coord@example.edu", guide_limit=3):
    university = University.objects.create(name=name, status=University.Status.APPROVED)
    department = Department.objects.create(university=university, name="Computing")
    coordinator = User.objects.create_user(email=coordinator_email, password="StrongPass-1234!", name="Coordinator", role=User.Role.COORDINATOR, university=university)
    coordinator.managed_departments.add(department)
    batch = Batch.objects.create(department=department, name="2026", min_team_size=2, max_team_size=5, guide_load_limit=guide_limit)
    student = User.objects.create_user(email=f"student-{name.lower()}@example.edu", password="StrongPass-1234!", name="Student", role=User.Role.STUDENT, university=university, department=department, roll_number=f"{name}-001")
    BatchMembership.objects.create(batch=batch, user=student, role=BatchMembership.Role.STUDENT)
    guide = User.objects.create_user(email=f"guide-{name.lower()}@example.edu", password="StrongPass-1234!", name="Guide", role=User.Role.GUIDE, university=university, department=department)
    BatchMembership.objects.create(batch=batch, user=guide, role=BatchMembership.Role.GUIDE)
    team = Team.objects.create(batch=batch, name="Team One", created_by=student)
    TeamMembership.objects.create(batch=batch, team=team, student=student)
    return university, department, coordinator, batch, student, guide, team


def submit_topic(client, team, title="Water Quality Monitor", abstract="A useful student project proposal."):
    return client.post(reverse("topic_proposal", args=[team.id]), {"title": title, "abstract": abstract})


def test_topic_submission_is_team_scoped_and_stored_as_version_one(client):
    _, _, _, _, student, _, team = setup_cycle()
    _, _, _, _, other_student, _, other_team = setup_cycle("South", "other-coord@example.edu")
    client.force_login(student)
    response = submit_topic(client, team)
    assert response.status_code == 302
    proposal = TopicProposal.objects.get(team=team)
    assert (proposal.version, proposal.status) == (1, TopicProposal.Status.SUBMITTED)
    response = client.get(reverse("topic_proposal", args=[other_team.id]))
    assert response.status_code == 404
    assert not TopicProposal.objects.filter(team=other_team).exists()
    assert other_student.university_id != student.university_id


def test_guide_preferences_save_explicit_rank_order(client):
    _, _, _, batch, student, guide_one, team = setup_cycle()
    guide_two = User.objects.create_user(email="guide-two@example.edu", password="StrongPass-1234!", name="Guide Two", role=User.Role.GUIDE, university=student.university, department=student.department)
    BatchMembership.objects.create(batch=batch, user=guide_two, role=BatchMembership.Role.GUIDE)
    client.force_login(student)
    response = client.post(reverse("guide_preferences", args=[team.id]), {f"rank_{guide_one.id}": "2", f"rank_{guide_two.id}": "1"})
    assert response.status_code == 302
    assert list(team.guide_preferences.order_by("rank").values_list("guide_id", flat=True)) == [guide_two.id, guide_one.id]


def test_coordinator_assignment_exposes_load_and_writes_audit(client):
    university, _, coordinator, _, student, guide, team = setup_cycle()
    client.force_login(student)
    submit_topic(client, team)
    client.force_login(coordinator)
    response = client.get(reverse("guide_assignment", args=[team.id]))
    assert response.status_code == 200
    assert b"0 / 3 teams" in response.content
    response = client.post(reverse("guide_assignment", args=[team.id]), {"guide_id": guide.id})
    assert response.status_code == 302
    assignment = GuideAssignment.objects.get(team=team, active=True)
    assert assignment.guide_id == guide.id
    assert AuditEvent.objects.filter(university=university, event_type="guide_assignment.changed", object_id=team.id).exists()


def test_guide_decision_is_scoped_audited_and_allows_a_revised_version(client):
    university, _, coordinator, _, student, guide, team = setup_cycle()
    client.force_login(student)
    submit_topic(client, team)
    client.force_login(coordinator)
    client.post(reverse("guide_assignment", args=[team.id]), {"guide_id": guide.id})
    client.force_login(guide)
    response = client.post(reverse("topic_decision", args=[team.id]), {"decision": TopicDecision.Decision.CHANGES_REQUESTED, "comment": "Please explain the validation plan."})
    assert response.status_code == 302
    first = TopicProposal.objects.get(team=team, version=1)
    assert first.status == TopicProposal.Status.CHANGES_REQUESTED
    decision = TopicDecision.objects.get(proposal=first)
    assert decision.guide_id == guide.id
    assert AuditEvent.objects.filter(university=university, event_type="topic_decision.created", object_id=first.id).exists()
    client.force_login(student)
    response = submit_topic(client, team, title="Water Quality Monitor Revised", abstract="Updated methods and validation plan.")
    assert response.status_code == 302
    assert TopicProposal.objects.filter(team=team).count() == 2
    assert TopicProposal.objects.get(team=team, version=2).status == TopicProposal.Status.SUBMITTED
    assert TopicDecision.objects.get(proposal=first).comment == "Please explain the validation plan."


def test_guide_cannot_decide_for_unassigned_or_foreign_team(client):
    _, _, _, _, _, guide, own_team = setup_cycle()
    _, _, foreign_coordinator, _, student_two, foreign_guide, foreign_team = setup_cycle("South", "other-coord@example.edu")
    client.force_login(guide)
    response = client.post(reverse("topic_decision", args=[own_team.id]), {"decision": "approved", "comment": "Looks good."})
    assert response.status_code == 404
    client.force_login(student_two)
    submit_topic(client, foreign_team)
    client.force_login(foreign_coordinator)
    client.post(reverse("guide_assignment", args=[foreign_team.id]), {"guide_id": foreign_guide.id})
    client.force_login(guide)
    response = client.post(reverse("topic_decision", args=[foreign_team.id]), {"decision": "approved", "comment": "Looks good."})
    assert response.status_code == 404
    assert not TopicDecision.objects.exists()
    assert student_two.university_id != guide.university_id


def test_guide_load_limit_blocks_additional_assignment(client):
    _, _, coordinator, batch, student, guide, first_team = setup_cycle(guide_limit=1)
    second_student = User.objects.create_user(email="second@example.edu", password="StrongPass-1234!", name="Second", role=User.Role.STUDENT, university=student.university, department=student.department, roll_number="R002")
    BatchMembership.objects.create(batch=batch, user=second_student, role=BatchMembership.Role.STUDENT)
    second_team = Team.objects.create(batch=batch, name="Team Two", created_by=second_student)
    TeamMembership.objects.create(batch=batch, team=second_team, student=second_student)
    client.force_login(student)
    submit_topic(client, first_team)
    client.force_login(second_student)
    submit_topic(client, second_team)
    client.force_login(coordinator)
    assert client.post(reverse("guide_assignment", args=[first_team.id]), {"guide_id": guide.id}).status_code == 302
    response = client.post(reverse("guide_assignment", args=[second_team.id]), {"guide_id": guide.id})
    assert response.status_code == 400
    assert GuideAssignment.objects.filter(guide=guide, active=True, team__batch=batch).count() == 1


@pytest.mark.parametrize("choice,expected_status", [
    (TopicDecision.Decision.APPROVED, TopicProposal.Status.APPROVED),
])
def test_terminal_topic_decisions_do_not_allow_resubmission(client, choice, expected_status):
    _, _, coordinator, _, student, guide, team = setup_cycle()
    client.force_login(student)
    submit_topic(client, team)
    client.force_login(coordinator)
    client.post(reverse("guide_assignment", args=[team.id]), {"guide_id": guide.id})
    client.force_login(guide)
    assert client.post(reverse("topic_decision", args=[team.id]), {"decision": choice, "comment": "Decision recorded."}).status_code == 302
    client.force_login(student)
    response = submit_topic(client, team, title="Unexpected new version", abstract="Should not be accepted.")
    assert response.status_code == 400
    assert TopicProposal.objects.get(team=team, version=1).status == expected_status
    assert TopicProposal.objects.filter(team=team).count() == 1


def test_rejected_topic_can_be_replaced_with_a_new_version(client):
    _, _, coordinator, _, student, guide, team = setup_cycle()
    client.force_login(student)
    submit_topic(client, team)
    client.force_login(coordinator)
    client.post(reverse("guide_assignment", args=[team.id]), {"guide_id": guide.id})
    client.force_login(guide)
    client.post(reverse("topic_decision", args=[team.id]), {"decision": TopicDecision.Decision.REJECTED, "comment": "The scope does not fit this batch."})
    client.force_login(student)
    response = submit_topic(client, team, title="Replacement topic", abstract="A new scope for the capstone.")
    assert response.status_code == 302
    assert TopicProposal.objects.get(team=team, version=2).status == TopicProposal.Status.SUBMITTED


def test_reassignment_preserves_history_and_logs_both_guide_ids(client):
    university, _, coordinator, batch, student, first_guide, team = setup_cycle()
    second_guide = User.objects.create_user(email="guide-two@example.edu", password="StrongPass-1234!", name="Guide Two", role=User.Role.GUIDE, university=university, department=student.department)
    BatchMembership.objects.create(batch=batch, user=second_guide, role=BatchMembership.Role.GUIDE)
    client.force_login(student)
    submit_topic(client, team)
    client.force_login(coordinator)
    client.post(reverse("guide_assignment", args=[team.id]), {"guide_id": first_guide.id})
    client.post(reverse("guide_assignment", args=[team.id]), {"guide_id": second_guide.id})
    old = GuideAssignment.objects.get(team=team, guide=first_guide)
    current = GuideAssignment.objects.get(team=team, active=True)
    event = AuditEvent.objects.filter(event_type="guide_assignment.changed", object_id=team.id).order_by("-id").first()
    assert old.active is False and old.ended_at is not None
    assert current.guide_id == second_guide.id
    assert event.details == {"previous_guide_id": first_guide.id, "new_guide_id": second_guide.id}


def test_audit_events_are_append_only():
    university, _, coordinator, _, _, _, team = setup_cycle()
    event = AuditEvent.objects.create(university=university, actor=coordinator, event_type="test.event", object_type="team", object_id=team.id)
    event.event_type = "changed.event"
    with pytest.raises(ValidationError):
        event.save()
    with pytest.raises(ValidationError):
        event.delete()
    assert AuditEvent.objects.get(pk=event.pk).event_type == "test.event"
