from datetime import timedelta
from decimal import Decimal

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from core.models import (
    AuditEvent,
    Batch,
    BatchMembership,
    CriterionMark,
    Department,
    GuideAssignment,
    GuidePreference,
    Milestone,
    MilestoneFileRequirement,
    MilestoneReviewer,
    Review,
    RubricCriterion,
    Submission,
    SubmissionFile,
    Team,
    TeamMembership,
    TopicDecision,
    TopicProposal,
    University,
    User,
)


class Command(BaseCommand):
    help = "Create or refresh a small, fictional capstone demo university."

    @transaction.atomic
    def handle(self, *args, **options):
        university = University.objects.filter(is_demo=True).first()
        if university is None:
            university = University.objects.create(
                name="Capstone Demo University", is_demo=True, status=University.Status.APPROVED,
                approved_at=timezone.now(),
            )
        else:
            university.status = University.Status.APPROVED
            if not university.approved_at:
                university.approved_at = timezone.now()
            university.save(update_fields=["status", "approved_at"])

        department, _ = Department.objects.get_or_create(university=university, name="Computing")
        coordinator = self._user("coordinator@demo.capstone.test", "Demo Coordinator", User.Role.COORDINATOR, university, department)
        coordinator.managed_departments.add(department)
        guides = [
            self._user("guide.one@demo.capstone.test", "Avery Guide", User.Role.GUIDE, university, department),
            self._user("guide.two@demo.capstone.test", "Riley Guide", User.Role.GUIDE, university, department),
        ]
        students = [
            self._user(f"student.{number:02d}@demo.capstone.test", f"Demo Student {number:02d}", User.Role.STUDENT, university, department, f"D{number:03d}")
            for number in range(1, 7)
        ]

        completed_batch, _ = Batch.objects.get_or_create(
            department=department, name="Showcase 2025–26",
            defaults={"min_team_size": 2, "max_team_size": 4, "guide_load_limit": 4},
        )
        active_batch, _ = Batch.objects.get_or_create(
            department=department, name="Showcase 2026–27",
            defaults={"min_team_size": 2, "max_team_size": 4, "guide_load_limit": 4},
        )
        for batch in (completed_batch, active_batch):
            for guide in guides:
                BatchMembership.objects.get_or_create(batch=batch, user=guide, defaults={"role": BatchMembership.Role.GUIDE})
        for student in students[:2]:
            BatchMembership.objects.get_or_create(batch=completed_batch, user=student, defaults={"role": BatchMembership.Role.STUDENT})
        for student in students[2:]:
            BatchMembership.objects.get_or_create(batch=active_batch, user=student, defaults={"role": BatchMembership.Role.STUDENT})

        alpha = self._team(completed_batch, "Team Aurora", coordinator, students[:2])
        beta = self._team(active_batch, "Team Redwood", coordinator, students[2:4])
        gamma = self._team(active_batch, "Team Orbit", coordinator, students[4:5])
        self._topic(alpha, guides[0], coordinator, TopicProposal.Status.APPROVED, "Low-cost water quality monitor", "A low-cost sensor station that records and validates local water-quality measurements.")
        self._topic(beta, guides[1], coordinator, TopicProposal.Status.CHANGES_REQUESTED, "Campus energy dashboard", "A dashboard for measuring building energy use and proposing practical reductions.")
        self._preferences(alpha, guides)
        self._completed_milestone(completed_batch, alpha, coordinator, guides[0], students[:2])

        self.stdout.write(self.style.SUCCESS(
            f"Demo data is ready in {university.name}. Demo logins are coordinator@demo.capstone.test, guide.one@demo.capstone.test, and student.01@demo.capstone.test."
        ))
        self.stdout.write(f"Dashboard examples: {alpha.name} (reviewed), {beta.name} (changes requested), {gamma.name} (incomplete); student.06 is unassigned.")

    def _user(self, email, name, role, university, department, roll_number=""):
        user = User.objects.filter(email=email).first()
        if user and (user.role == User.Role.PLATFORM_ADMIN or user.university_id != university.pk):
            raise CommandError(f"Refusing to take over non-demo account {email}.")
        if user is None:
            user = User.objects.create_user(email=email, password=None, name=name, role=role, university=university, department=department, roll_number=roll_number, is_active=True)
        else:
            user.name = name
            user.role = role
            user.university = university
            user.department = department
            user.roll_number = roll_number
            user.is_active = True
            user.set_unusable_password()
            user.save(update_fields=["name", "role", "university", "department", "roll_number", "is_active", "password"])
        return user

    def _team(self, batch, name, coordinator, students):
        team, _ = Team.objects.get_or_create(batch=batch, name=name, defaults={"created_by": coordinator})
        for student in students:
            TeamMembership.objects.get_or_create(batch=batch, team=team, student=student)
        return team

    def _topic(self, team, guide, coordinator, status, title, abstract):
        assignment = GuideAssignment.objects.filter(team=team, active=True).first()
        if assignment is None:
            assignment = GuideAssignment.objects.create(team=team, guide=guide, assigned_by=coordinator)
            AuditEvent.objects.create(
                university=team.batch.department.university, actor=coordinator, event_type="guide_assignment.changed",
                object_type="team", object_id=team.pk, details={"previous_guide_id": None, "new_guide_id": guide.pk},
            )
        proposal, created = TopicProposal.objects.get_or_create(
            team=team, version=1, defaults={"title": title, "abstract": abstract, "status": status},
        )
        if not created and proposal.status != status:
            previous_status = proposal.status
            proposal.status = status
            proposal.save(update_fields=["status"])
            decision = TopicDecision.objects.filter(proposal=proposal).first()
            comment = "Approved for the showcase." if status == TopicProposal.Status.APPROVED else "Please make the scope and validation plan more specific."
            if decision:
                decision.decision = status
                decision.comment = comment
                decision.save(update_fields=["decision", "comment"])
                AuditEvent.objects.create(
                    university=team.batch.department.university, actor=assignment.guide,
                    event_type="topic_decision.changed", object_type="topic_proposal", object_id=proposal.pk,
                    details={"decision_id": decision.pk, "previous_decision": previous_status, "decision": status, "proposal_version": proposal.version},
                )
        decision_value = status
        if status in {TopicProposal.Status.APPROVED, TopicProposal.Status.CHANGES_REQUESTED}:
            decision, created = TopicDecision.objects.get_or_create(
                proposal=proposal, defaults={
                    "guide": assignment.guide, "decision": decision_value,
                    "comment": "Approved for the showcase." if status == TopicProposal.Status.APPROVED else "Please make the scope and validation plan more specific.",
                },
            )
            if created:
                AuditEvent.objects.create(
                    university=team.batch.department.university, actor=assignment.guide, event_type="topic_decision.created",
                    object_type="topic_proposal", object_id=proposal.pk,
                    details={"decision_id": decision.pk, "decision": decision_value, "proposal_version": proposal.version},
                )

    def _preferences(self, team, guides):
        for rank, guide in enumerate(guides, start=1):
            GuidePreference.objects.get_or_create(team=team, guide=guide, defaults={"rank": rank})

    def _completed_milestone(self, batch, team, coordinator, reviewer, students):
        milestone, _ = Milestone.objects.get_or_create(
            batch=batch, name="Final Design Review",
            defaults={"deadline": timezone.now() - timedelta(days=7), "maximum_marks": Decimal("100"), "created_by": coordinator},
        )
        requirement, _ = MilestoneFileRequirement.objects.get_or_create(
            milestone=milestone, name="Final report",
            defaults={"allowed_extensions": ["pdf"], "max_size_bytes": 2 * 1024 * 1024, "required": True},
        )
        criterion_a, _ = RubricCriterion.objects.get_or_create(
            milestone=milestone, name="Analysis",
            defaults={"max_marks": Decimal("10"), "weight": Decimal("40"), "position": 1},
        )
        criterion_b, _ = RubricCriterion.objects.get_or_create(
            milestone=milestone, name="Validation",
            defaults={"max_marks": Decimal("10"), "weight": Decimal("60"), "position": 2},
        )
        MilestoneReviewer.objects.get_or_create(milestone=milestone, team=team, defaults={"reviewer": reviewer, "assigned_by": coordinator})
        submission, _ = Submission.objects.get_or_create(team=team, milestone=milestone, version=1, defaults={"is_late": False})
        if not SubmissionFile.objects.filter(submission=submission, requirement=requirement).exists():
            demo_pdf = b"%PDF-1.4\nFictional demo report.\n"
            file_row = SubmissionFile(
                submission=submission, requirement=requirement,
                file=ContentFile(demo_pdf, name="demo-report.pdf"),
                original_name="demo-report.pdf", size_bytes=len(demo_pdf),
            )
            file_row.save()
        review, _ = Review.objects.get_or_create(submission=submission, defaults={"reviewer": reviewer, "feedback": "Clear report. The validation section is especially strong."})
        for student, score_a, score_b in ((students[0], Decimal("8"), Decimal("9")), (students[1], Decimal("5"), Decimal("10"))):
            for criterion, score in ((criterion_a, score_a), (criterion_b, score_b)):
                mark, created = CriterionMark.objects.get_or_create(review=review, student=student, criterion=criterion, defaults={"score": score})
                if created:
                    AuditEvent.objects.create(
                        university=batch.department.university, actor=reviewer, event_type="mark.changed",
                        object_type="criterion_mark", object_id=mark.pk,
                        details={"submission_id": submission.pk, "student_id": student.pk, "criterion_id": criterion.pk, "old_score": None, "new_score": str(score), "reason": "demo review entry"},
                    )
        if not milestone.published_at:
            milestone.published_at = timezone.now()
            milestone.published_by = coordinator
        if not milestone.locked_at:
            milestone.locked_at = timezone.now()
            milestone.locked_by = coordinator
        milestone.save(update_fields=["published_at", "published_by", "locked_at", "locked_by"])
