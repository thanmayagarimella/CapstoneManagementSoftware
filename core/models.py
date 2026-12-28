import hashlib
import secrets
from datetime import timedelta

from django.contrib.auth.models import AbstractUser, UserManager
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone


class University(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending approval"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    name = models.CharField(max_length=200, unique=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    approved_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.name


class UserManagerWithRole(UserManager):
    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError("An email address is required")
        email = self.normalize_email(email).lower()
        return super().create_user(username=email, email=email, password=password, **extra_fields)

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("role", User.Role.PLATFORM_ADMIN)
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_active", True)
        return self.create_user(email, password, **extra_fields)


class User(AbstractUser):
    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["name"]
    class Role(models.TextChoices):
        PLATFORM_ADMIN = "platform_admin", "Platform admin"
        COORDINATOR = "coordinator", "Coordinator"
        GUIDE = "guide", "Guide"
        STUDENT = "student", "Student"

    username = models.EmailField(unique=True)
    email = models.EmailField(unique=True)
    name = models.CharField(max_length=200)
    university = models.ForeignKey(University, null=True, blank=True, on_delete=models.PROTECT, related_name="users")
    department = models.ForeignKey("Department", null=True, blank=True, on_delete=models.PROTECT, related_name="users")
    managed_departments = models.ManyToManyField("Department", blank=True, related_name="coordinators")
    roll_number = models.CharField(max_length=80, blank=True)
    role = models.CharField(max_length=20, choices=Role.choices)

    objects = UserManagerWithRole()

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.strip().lower()
            self.username = self.email
        super().save(*args, **kwargs)

    class Meta:
        constraints = [models.CheckConstraint(
            condition=(Q(role="platform_admin", university__isnull=True) | Q(role__in=["coordinator", "guide", "student"], university__isnull=False)),
            name="user_role_matches_university_scope",
        ), models.UniqueConstraint(Lower("roll_number"), "university", condition=Q(roll_number__gt=""), name="unique_roll_number_per_university")]

    def visible_departments(self):
        if self.role == self.Role.PLATFORM_ADMIN:
            return Department.objects.all()
        departments = Department.objects.filter(university_id=self.university_id)
        if self.role == self.Role.COORDINATOR:
            return departments.filter(coordinators=self)
        return departments.filter(pk=self.department_id)

    def __str__(self):
        return self.email


class Department(models.Model):
    university = models.ForeignKey(University, on_delete=models.CASCADE, related_name="departments")
    name = models.CharField(max_length=160)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["university", "name"], name="unique_department_per_university")]

    def __str__(self):
        return self.name


class Batch(models.Model):
    class LatePolicy(models.TextChoices):
        ACCEPT_FLAG = "accept_flag", "Accept and flag as late"
        REJECT = "reject", "Reject late submissions"

    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="batches")
    name = models.CharField(max_length=120)
    min_team_size = models.PositiveSmallIntegerField(default=2)
    max_team_size = models.PositiveSmallIntegerField(default=5)
    guide_load_limit = models.PositiveSmallIntegerField(default=5)
    review_time_limit_days = models.PositiveSmallIntegerField(default=14)
    late_policy = models.CharField(max_length=16, choices=LatePolicy.choices, default=LatePolicy.ACCEPT_FLAG)
    guide_label = models.CharField(max_length=40, default="Guide")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["department", "name"], name="unique_batch_per_department"),
            models.CheckConstraint(condition=Q(min_team_size__gte=1), name="batch_min_team_size_positive"),
            models.CheckConstraint(condition=Q(max_team_size__gte=1), name="batch_max_team_size_positive"),
            models.CheckConstraint(condition=Q(min_team_size__lte=models.F("max_team_size")), name="batch_min_team_size_lte_max"),
            models.CheckConstraint(condition=Q(guide_load_limit__gte=1), name="batch_guide_limit_positive"),
            models.CheckConstraint(condition=Q(review_time_limit_days__gte=1), name="batch_review_days_positive"),
        ]

    def __str__(self):
        return f"{self.department.name} / {self.name}"


class BatchMembership(models.Model):
    class Role(models.TextChoices):
        STUDENT = "student", "Student"
        GUIDE = "guide", "Guide"

    batch = models.ForeignKey(Batch, on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="batch_memberships")
    role = models.CharField(max_length=10, choices=Role.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["batch", "user"], name="unique_user_per_batch")]

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.batch_id and self.user_id:
            if self.user.university_id != self.batch.department.university_id:
                raise ValidationError("Batch member and batch must belong to the same university.")
            if self.user.department_id != self.batch.department_id:
                raise ValidationError("Batch member and batch must belong to the same department.")
            expected_role = self.Role.STUDENT if self.user.role == User.Role.STUDENT else self.Role.GUIDE if self.user.role == User.Role.GUIDE else None
            if expected_role != self.role:
                raise ValidationError("Batch membership role must match the user's student or guide role.")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class Team(models.Model):
    batch = models.ForeignKey(Batch, on_delete=models.CASCADE, related_name="teams")
    name = models.CharField(max_length=120)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="created_teams")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["batch", "name"], name="unique_team_name_per_batch")]

    def __str__(self):
        return self.name


class TopicProposal(models.Model):
    class Status(models.TextChoices):
        SUBMITTED = "submitted", "Awaiting guide decision"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        CHANGES_REQUESTED = "changes_requested", "Changes requested"

    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="topic_proposals")
    version = models.PositiveSmallIntegerField()
    title = models.CharField(max_length=250)
    abstract = models.TextField(max_length=10000)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SUBMITTED)
    submitted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-version"]
        constraints = [models.UniqueConstraint(fields=["team", "version"], name="unique_topic_version_per_team")]


class GuidePreference(models.Model):
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="guide_preferences")
    guide = models.ForeignKey(User, on_delete=models.CASCADE, related_name="team_preferences")
    rank = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ["rank"]
        constraints = [
            models.UniqueConstraint(fields=["team", "guide"], name="unique_guide_preference_per_team"),
            models.UniqueConstraint(fields=["team", "rank"], name="unique_guide_preference_rank"),
            models.CheckConstraint(condition=Q(rank__gte=1, rank__lte=5), name="guide_preference_rank_1_to_5"),
        ]


class GuideAssignment(models.Model):
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="guide_assignments")
    guide = models.ForeignKey(User, on_delete=models.PROTECT, related_name="guide_assignments")
    assigned_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="guide_assignments_made")
    assigned_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["team"], condition=Q(active=True), name="one_active_guide_per_team")]


class TopicDecision(models.Model):
    class Decision(models.TextChoices):
        APPROVED = "approved", "Approve"
        REJECTED = "rejected", "Reject"
        CHANGES_REQUESTED = "changes_requested", "Request changes"

    proposal = models.OneToOneField(TopicProposal, on_delete=models.CASCADE, related_name="decision")
    guide = models.ForeignKey(User, on_delete=models.PROTECT, related_name="topic_decisions")
    decision = models.CharField(max_length=20, choices=Decision.choices)
    comment = models.TextField(max_length=4000)
    created_at = models.DateTimeField(auto_now_add=True)


class AuditEvent(models.Model):
    university = models.ForeignKey(University, on_delete=models.PROTECT, related_name="audit_events")
    actor = models.ForeignKey(User, on_delete=models.PROTECT, related_name="audit_events")
    event_type = models.CharField(max_length=60)
    object_type = models.CharField(max_length=60)
    object_id = models.PositiveBigIntegerField()
    details = models.JSONField(default=dict)
    occurred_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-occurred_at", "-id"]

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        if self.pk and AuditEvent.objects.filter(pk=self.pk).exists():
            raise ValidationError("Audit events are append-only.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Audit events are append-only.")


class TeamMembership(models.Model):
    batch = models.ForeignKey(Batch, on_delete=models.CASCADE, related_name="team_memberships")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="memberships")
    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="team_memberships")
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["batch", "student"], name="student_one_team_per_batch"),
            models.UniqueConstraint(fields=["team", "student"], name="student_once_per_team"),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.team_id and self.batch_id and self.team.batch_id != self.batch_id:
            raise ValidationError("Team and membership must belong to the same batch.")
        if self.student_id and self.batch_id:
            member = BatchMembership.objects.filter(batch_id=self.batch_id, user_id=self.student_id, role=BatchMembership.Role.STUDENT).exists()
            if not member:
                raise ValidationError("A team member must be a student in the batch.")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class TeamInvitation(models.Model):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        USED = "used", "Used"
        REVOKED = "revoked", "Revoked"

    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="invitations")
    email = models.EmailField()
    invited_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="team_invitations_sent")
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    created_at = models.DateTimeField(auto_now_add=True)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["team", "email"], condition=Q(status="open"), name="unique_open_team_invite")]

    @classmethod
    def issue(cls, *, team, email, invited_by, lifetime=timedelta(days=7)):
        token = secrets.token_urlsafe(32)
        invitation = cls.objects.create(
            team=team, email=email.strip().lower(), invited_by=invited_by,
            token_hash=Invite.hash_token(token), expires_at=timezone.now() + lifetime,
        )
        return invitation, token

    def is_usable(self):
        return self.status == self.Status.OPEN and self.expires_at > timezone.now()


class Invite(models.Model):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        USED = "used", "Used"
        REVOKED = "revoked", "Revoked"

    university = models.ForeignKey(University, on_delete=models.CASCADE, related_name="invites")
    email = models.EmailField()
    role = models.CharField(max_length=20, choices=[(r, label) for r, label in User.Role.choices if r != User.Role.PLATFORM_ADMIN])
    roll_number = models.CharField(max_length=80, blank=True)
    department = models.ForeignKey(Department, null=True, blank=True, on_delete=models.CASCADE)
    batch = models.ForeignKey(Batch, null=True, blank=True, on_delete=models.CASCADE, related_name="invites")
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="created_invites")
    created_at = models.DateTimeField(auto_now_add=True)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["university", "email"], condition=Q(status="open"), name="unique_open_university_invite")]

    @staticmethod
    def hash_token(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    @classmethod
    def issue(cls, *, university, email, role, created_by, department=None, batch=None, roll_number="", lifetime=timedelta(days=7)):
        token = secrets.token_urlsafe(32)
        invite = cls.objects.create(
            university=university, email=email.strip().lower(), role=role, created_by=created_by,
            department=department, batch=batch, roll_number=roll_number.strip(),
            token_hash=cls.hash_token(token), expires_at=timezone.now() + lifetime,
        )
        return invite, token

    def is_usable(self):
        return (
            self.status == self.Status.OPEN and self.expires_at > timezone.now()
            and self.university.status == University.Status.APPROVED
            and (self.batch_id is None or (self.batch.department.university_id == self.university_id and self.batch.department_id == self.department_id and self.role in {User.Role.STUDENT, User.Role.GUIDE}))
        )

    def __str__(self):
        return f"{self.email} ({self.role})"
