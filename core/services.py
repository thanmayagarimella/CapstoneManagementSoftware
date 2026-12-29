import csv
import io
from zipfile import ZipFile
from contextlib import closing
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Q, Sum
from openpyxl import load_workbook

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

ROSTER_HEADERS = ["name", "email", "role", "roll_number"]
MAX_ROSTER_ROWS = 500


def _excel_rows(upload):
    with ZipFile(upload) as archive:
        if len(archive.infolist()) > 200 or sum(item.file_size for item in archive.infolist()) > 12 * 1024 * 1024:
            return [], "Workbook is too large. Copy the roster into a fresh template."
    upload.seek(0)
    with closing(load_workbook(upload, read_only=True, keep_links=False)) as book:
        if len(book.worksheets) != 1:
            return [], "Use one worksheet for all students and guides."
        sheet = book.worksheets[0]
        sheet.reset_dimensions()
        records = []
        for number, cells in enumerate(sheet.iter_rows(), 1):
            if number > MAX_ROSTER_ROWS + 1:
                return [], "Use only rows 2–501 for invitations."
            values = [str(c.value).strip() if c.value is not None else "" for c in cells]
            if any(values[4:]):
                return [], f"Row {number} contains extra columns. Use only columns A–D."
            if number == 1:
                if [v.lower().replace(" ", "_") for v in values[:4]] != ROSTER_HEADERS:
                    return [], "Use the template headers: Name, Email, Role, Roll number."
                continue
            if not any(values):
                continue
            record = dict(zip(ROSTER_HEADERS, values))
            if any(c.data_type in {"f", "e"} for c in cells):
                record["error"] = "Replace formulas or Excel errors with plain values."
            records.append((number, record))
    return records, None


def preview_roster(upload, batch):
    if upload.size > 2 * 1024 * 1024:
        return [], "Roster exceeds the 2 MiB upload limit."
    if upload.name.lower().endswith(".xlsx"):
        try:
            records, error = _excel_rows(upload)
        except Exception:
            # Invalid ZIP, XML and workbook metadata raise different parser errors.
            return [], "Cannot read this workbook. Save an unencrypted .xlsx file using the template."
        if error:
            return [], error
        return _validate_roster(records, batch)
    if not upload.name.lower().endswith(".csv"):
        return [], "Choose an Excel (.xlsx) or CSV file."
    try:
        text = upload.read().decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        if reader.fieldnames != ROSTER_HEADERS:
            return [], "Header must be exactly: name,email,role,roll_number."
        return _validate_roster(enumerate(reader, start=2), batch)
    except UnicodeDecodeError:
        return [], "CSV must be UTF-8 encoded."
    except csv.Error:
        return [], "Cannot read this CSV. Check the quotes and column separators."


def _validate_roster(records, batch):
    rows = []
    for row_number, raw in records:
        if len(rows) >= MAX_ROSTER_ROWS:
            return [], f"Roster may contain at most {MAX_ROSTER_ROWS} data rows."
        row = {
            "row_number": row_number,
            "name": (raw.get("name") or "").strip(),
            "email": (raw.get("email") or "").strip().lower(),
            "role": (raw.get("role") or "").strip().lower(),
            "roll_number": (raw.get("roll_number") or "").strip(),
            "errors": [raw["error"]] if raw.get("error") else [],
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
        return [], "Roster contains no data rows."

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
