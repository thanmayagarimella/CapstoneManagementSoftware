from dataclasses import dataclass
from datetime import timedelta

from django.utils import timezone

from .models import (
    BatchMembership,
    GuideAssignment,
    MilestoneReviewer,
    Review,
    Submission,
    TeamMembership,
    TopicDecision,
    TopicProposal,
    User,
)


@dataclass(frozen=True)
class DashboardStatus:
    code: str
    label: str
    reason: str
    actor: str
    days_waiting: int
    priority: int
    recipient_ids: tuple[int, ...] = ()
    deadline: object | None = None
    milestone_id: int | None = None


STATUS_PRIORITY = {
    "submission_overdue": 10,
    "review_overdue": 20,
    "changes_requested": 30,
    "topic_awaiting_decision": 40,
    "no_guide_assigned": 50,
    "no_topic_submitted": 60,
    "team_incomplete": 70,
    "on_track": 1000,
}


def _days_waiting(since, now):
    if not since:
        return 0
    return max(0, (now - since).days)


def _student_ids(team):
    return tuple(TeamMembership.objects.filter(team=team).values_list("student_id", flat=True))


def _coordinator_ids(team):
    return tuple(
        User.objects.filter(role=User.Role.COORDINATOR, managed_departments=team.batch.department)
        .values_list("id", flat=True)
        .distinct()
    )


def evaluate_team(team, *, now=None):
    """Return every active blocker for a team, ordered from most urgent to least."""
    now = now or timezone.now()
    statuses = []
    students = _student_ids(team)
    student_count = len(students)
    if student_count < team.batch.min_team_size:
        statuses.append(DashboardStatus(
            "team_incomplete", "Team incomplete",
            f"Team has {student_count} of {team.batch.min_team_size} required students.",
            "students", _days_waiting(team.created_at, now), STATUS_PRIORITY["team_incomplete"], students,
        ))

    proposal = team.topic_proposals.order_by("-version").first()
    assignment = GuideAssignment.objects.filter(team=team, active=True).select_related("guide").first()
    if not proposal:
        statuses.append(DashboardStatus(
            "no_topic_submitted", "No topic submitted", "The team has not submitted a topic proposal.",
            "students", _days_waiting(team.created_at, now), STATUS_PRIORITY["no_topic_submitted"], students,
        ))
    elif proposal.status in {TopicProposal.Status.CHANGES_REQUESTED, TopicProposal.Status.REJECTED}:
        decision = TopicDecision.objects.filter(proposal=proposal).first()
        reason = "The guide requested changes; submit a revised topic." if proposal.status == TopicProposal.Status.CHANGES_REQUESTED else "The guide rejected this topic; submit another proposal."
        statuses.append(DashboardStatus(
            "changes_requested", "Changes requested", reason, "students",
            _days_waiting(decision.created_at if decision else proposal.submitted_at, now),
            STATUS_PRIORITY["changes_requested"], students,
        ))
    elif proposal.status == TopicProposal.Status.SUBMITTED:
        if assignment:
            statuses.append(DashboardStatus(
                "topic_awaiting_decision", "Topic awaiting decision", f"Topic version {proposal.version} is awaiting {assignment.guide.name}.",
                "guide", _days_waiting(proposal.submitted_at, now), STATUS_PRIORITY["topic_awaiting_decision"], (assignment.guide_id,),
            ))
        else:
            statuses.append(DashboardStatus(
                "no_guide_assigned", "No guide assigned", "A topic is waiting for a coordinator to assign a guide.",
                "coordinator", _days_waiting(proposal.submitted_at, now), STATUS_PRIORITY["no_guide_assigned"], _coordinator_ids(team),
            ))

    overdue_submissions = []
    overdue_reviews = []
    missing_reviewer = []
    for milestone in team.batch.milestones.all():
        latest = Submission.objects.filter(team=team, milestone=milestone).order_by("-version").first()
        if not latest:
            if now > milestone.deadline:
                overdue_submissions.append((milestone, _days_waiting(milestone.deadline, now)))
            continue
        if Review.objects.filter(submission=latest).exists():
            continue
        review_due = latest.submitted_at + timedelta(days=team.batch.review_time_limit_days)
        if now <= review_due:
            continue
        reviewer_assignment = MilestoneReviewer.objects.filter(milestone=milestone, team=team).select_related("reviewer").first()
        days_overdue = _days_waiting(review_due, now)
        if reviewer_assignment:
            overdue_reviews.append((milestone, days_overdue, reviewer_assignment.reviewer))
        else:
            missing_reviewer.append((milestone, days_overdue))

    if overdue_submissions:
        milestone, days_waiting = max(overdue_submissions, key=lambda item: item[1])
        statuses.append(DashboardStatus(
            "submission_overdue", "Submission overdue", f"{milestone.name} passed its deadline without a team submission.",
            "students", days_waiting, STATUS_PRIORITY["submission_overdue"], students, milestone.deadline, milestone.pk,
        ))
    if overdue_reviews:
        milestone, days_waiting, reviewer = max(overdue_reviews, key=lambda item: item[1])
        statuses.append(DashboardStatus(
            "review_overdue", "Review pending beyond the batch limit", f"{milestone.name} has waited beyond its review time limit.",
            "reviewer", days_waiting, STATUS_PRIORITY["review_overdue"], (reviewer.pk,), milestone_id=milestone.pk,
        ))
    if missing_reviewer:
        milestone, days_waiting = max(missing_reviewer, key=lambda item: item[1])
        statuses.append(DashboardStatus(
            "no_guide_assigned", "No guide assigned", f"{milestone.name} has no reviewer assigned; a coordinator must assign one.",
            "coordinator", days_waiting, STATUS_PRIORITY["no_guide_assigned"], _coordinator_ids(team),
            milestone_id=milestone.pk,
        ))

    merged = {}
    for status in statuses:
        current = merged.get(status.code)
        if current:
            merged[status.code] = DashboardStatus(
                status.code, status.label, f"{current.reason} {status.reason}", status.actor,
                max(current.days_waiting, status.days_waiting), min(current.priority, status.priority),
                tuple(sorted(set(current.recipient_ids) | set(status.recipient_ids))), current.deadline or status.deadline,
                current.milestone_id or status.milestone_id,
            )
        else:
            merged[status.code] = status
    statuses = list(merged.values())
    if not statuses:
        statuses.append(DashboardStatus("on_track", "On track", "No overdue action is waiting.", "none", 0, STATUS_PRIORITY["on_track"]))
    return tuple(sorted(statuses, key=lambda status: (status.priority, -status.days_waiting, status.code)))
