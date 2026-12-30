from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile


def refuse_upload_without_storage(value):
    """Refuses a new file while there is nowhere to keep it. Saved files and links pass."""
    is_new = isinstance(value, UploadedFile) or not getattr(value, '_committed', True)
    if value and is_new and not settings.UPLOADS_ENABLED:
        raise ValidationError('Photo uploads are not set up yet. Add the R2 settings, then try again.')
