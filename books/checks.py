"""Django system checks for the books app (no database access)."""

from pathlib import Path

from django.conf import settings
from django.core.checks import Error

from books.utils.safe_move.archive import roots_overlap


def check_destination_root(app_configs, **kwargs):
    """Validate ``DESTINATION_ROOT`` (no database access).

    The setting, when present, must be an absolute path and must not overlap
    the configured archive root.
    """
    errors = []
    root = getattr(settings, "DESTINATION_ROOT", None)
    if not root:
        return errors
    if not Path(root).is_absolute():
        errors.append(
            Error("DESTINATION_ROOT must be an absolute path.", id="books.E001")
        )
        return errors
    archive_root = getattr(settings, "ARCHIVE_ROOT", None)
    if archive_root and roots_overlap(root, archive_root):
        errors.append(
            Error("DESTINATION_ROOT must not overlap the archive root.", id="books.E002")
        )
    return errors
