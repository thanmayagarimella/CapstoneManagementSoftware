from django.conf import settings
from django.core.files.storage import FileSystemStorage


class PrivateFileSystemStorage(FileSystemStorage):
    def __init__(self, *args, **kwargs):
        kwargs["location"] = None
        kwargs.setdefault("base_url", None)
        kwargs.setdefault("file_permissions_mode", 0o600)
        kwargs.setdefault("directory_permissions_mode", 0o700)
        super().__init__(*args, **kwargs)

    @property
    def location(self):
        return str(settings.PRIVATE_UPLOAD_ROOT)

    def url(self, name):
        raise ValueError("Private uploads do not have public URLs.")


private_storage = PrivateFileSystemStorage()
