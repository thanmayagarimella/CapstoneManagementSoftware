import csv
import io
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Q, Sum

from .models import Invite, User


def rubric_weight_total(milestone):
    total = milestone.criteria.aggregate(total=Sum("weight"))["total"]
    return total or Decimal("0")


def weighted_total(review, student, milestone):
    from .models import CriterionMark

    criteria = list(milestone.criteria.all())
    if not criteria or rubric_weight_total(milestone) != Decimal("100.00"):
        return None
    marks = {mark.criterion_id: mark.score for mark in CriterionMark.objects.filter(review=review, student=student, criterion__milestone=milestone)}
    if set(marks) != {criterion.pk for criterion in criteria}:
        return None
    total = sum(
        (marks[criterion.pk] / criterion.max_marks) * (criterion.weight / Decimal("100")) * milestone.maximum_marks
        for criterion in criteria
    )
    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def review_is_complete(review):
    from .models import CriterionMark, TeamMembership

    submission = review.submission
    student_ids = set(TeamMembership.objects.filter(team=submission.team).values_list("student_id", flat=True))
    criterion_ids = set(submission.milestone.criteria.values_list("id", flat=True))
    if not student_ids or not criterion_ids:
        return False
    pairs = set(CriterionMark.objects.filter(review=review).values_list("student_id", "criterion_id"))
    return pairs == {(student_id, criterion_id) for student_id in student_ids for criterion_id in criterion_ids}

CSV_HEADERS = ["name", "email", "role", "roll_number"]
MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_CSV_ROWS = 500


def preview_roster_csv(upload, batch):
    if upload.size > MAX_CSV_BYTES:
        return [], "CSV exceeds the 2 MiB upload limit."
    try:
        text = upload.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        return [], "CSV must be UTF-8 encoded."
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    if reader.fieldnames != CSV_HEADERS:
        return [], "Header must be exactly: name,email,role,roll_number."

    rows = []
    for row_number, raw in enumerate(reader, start=2):
        if len(rows) >= MAX_CSV_ROWS:
            return [], f"CSV may contain at most {MAX_CSV_ROWS} data rows."
        row = {
            "row_number": row_number,
            "name": (raw.get("name") or "").strip(),
            "email": (raw.get("email") or "").strip().lower(),
            "role": (raw.get("role") or "").strip().lower(),
            "roll_number": (raw.get("roll_number") or "").strip(),
            "errors": [],
        }
        if None in raw:
            row["errors"].append("Row contains more columns than the CSV header.")
        if not row["name"] or len(row["name"]) > 200:
            row["errors"].append("Name is required and must be at most 200 characters.")
        try:
            validate_email(row["email"])
        except ValidationError:
            row["errors"].append("A valid email is required.")
        if row["role"] not in {User.Role.STUDENT, User.Role.GUIDE}:
            row["errors"].append("Role must be student or guide.")
        if row["role"] == User.Role.STUDENT and not row["roll_number"]:
            row["errors"].append("Student roll number is required.")
        if len(row["roll_number"]) > 80:
            row["errors"].append("Roll number must be at most 80 characters.")
        row["batch_id"] = batch.pk
        rows.append(row)

    if not rows:
        return [], "CSV contains no data rows."

    email_seen = set()
    roll_seen = set()
    for row in rows:
        email = row["email"].casefold()
        if email in email_seen:
            row["errors"].append("Email is duplicated in this file.")
        email_seen.add(email)
        roll = row["roll_number"].casefold()
        if roll and roll in roll_seen:
            row["errors"].append("Roll number is duplicated in this file.")
        if roll:
            roll_seen.add(roll)

    emails = {row["email"] for row in rows if row["email"]}
    occupied_emails = set(User.objects.filter(email__in=emails).values_list("email", flat=True))
    occupied_emails.update(Invite.objects.filter(university=batch.department.university, status=Invite.Status.OPEN, email__in=emails).values_list("email", flat=True))
    rolls = {row["roll_number"] for row in rows if row["roll_number"]}
    roll_query = Q()
    for roll in rolls:
        roll_query |= Q(roll_number__iexact=roll)
    occupied_rolls = set(User.objects.filter(roll_query, university=batch.department.university).values_list("roll_number", flat=True)) if rolls else set()
    for row in rows:
        if row["email"] in occupied_emails:
            row["errors"].append("Email already has an account or open invite.")
        if row["roll_number"] and row["roll_number"].casefold() in {value.casefold() for value in occupied_rolls}:
            row["errors"].append("Roll number is already in use at this university.")
    return rows, None
