import hashlib
import secrets
from datetime import timedelta

from django.contrib.auth.models import AbstractUser, UserManager
from django.db import models
from django.db.models import Q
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
        )]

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


class Invite(models.Model):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        USED = "used", "Used"
        REVOKED = "revoked", "Revoked"

    university = models.ForeignKey(University, on_delete=models.CASCADE, related_name="invites")
    email = models.EmailField()
    role = models.CharField(max_length=20, choices=[(r, label) for r, label in User.Role.choices if r != User.Role.PLATFORM_ADMIN])
    department = models.ForeignKey(Department, null=True, blank=True, on_delete=models.CASCADE)
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="created_invites")
    created_at = models.DateTimeField(auto_now_add=True)
    used_at = models.DateTimeField(null=True, blank=True)

    @staticmethod
    def hash_token(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    @classmethod
    def issue(cls, *, university, email, role, created_by, department=None, lifetime=timedelta(days=7)):
        token = secrets.token_urlsafe(32)
        invite = cls.objects.create(
            university=university, email=email.strip().lower(), role=role, created_by=created_by,
            department=department, token_hash=cls.hash_token(token), expires_at=timezone.now() + lifetime,
        )
        return invite, token

    def is_usable(self):
        return self.status == self.Status.OPEN and self.expires_at > timezone.now() and self.university.status == University.Status.APPROVED

    def __str__(self):
        return f"{self.email} ({self.role})"
