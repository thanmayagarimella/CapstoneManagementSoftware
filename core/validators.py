import os
import zipfile

from django.core.exceptions import ValidationError

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
ALLOWED_EXTENSIONS = {"pdf", "docx", "pptx", "zip"}


def file_extension(name):
    return os.path.splitext(name or "")[1].lower().lstrip(".")


def validate_uploaded_file(upload):
    extension = file_extension(getattr(upload, "name", ""))
    if extension not in ALLOWED_EXTENSIONS:
        raise ValidationError("Allowed file types are PDF, DOCX, PPTX, and ZIP.")
    if upload.size <= 0 or upload.size > MAX_UPLOAD_BYTES:
        raise ValidationError("File must be non-empty and no larger than 20 MiB.")
    try:
        upload.seek(0)
        header = upload.read(8)
        upload.seek(0)
        if extension == "pdf":
            valid = header.startswith(b"%PDF-")
        else:
            valid = zipfile.is_zipfile(upload)
            upload.seek(0)
            if valid and extension in {"docx", "pptx"}:
                with zipfile.ZipFile(upload) as archive:
                    names = set(archive.namelist())
                valid = "[Content_Types].xml" in names and (
                    "word/document.xml" in names if extension == "docx" else "ppt/presentation.xml" in names
                )
    except (OSError, zipfile.BadZipFile):
        valid = False
    finally:
        upload.seek(0)
    if not valid:
        raise ValidationError("File contents do not match the selected file type.")
