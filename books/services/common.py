"""
Cover management service for handling book cover operations.
"""

import logging
import uuid
from pathlib import Path

from books.utils.image_utils import encode_cover_to_base64

logger = logging.getLogger("books.scanner")


def canonical_uuid(value):
    """Return the canonical lowercase uuid string for ``value``, or ``None``.

    The single shared rule for accepting a batch or move id: only a value that
    parses as a uuid may reach a path.  Returns the normalized form (lowercase,
    no braces, canonical hyphenation) or ``None`` for anything else.
    """
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _cover_data_uri(cover_path):
    """A JPEG data URI thumbnail (max 150x225 px), or None when unreadable."""
    import base64
    import io

    from PIL import Image

    from books.utils.cover_cache import CoverCache

    resolved = CoverCache.resolve_path(cover_path)
    try:
        im = Image.open(resolved).convert("RGB")
        im.thumbnail((150, 225))
        buf = io.BytesIO()
        im.save(buf, format="JPEG")
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None


def _target_parts(target, book=None):
    """Split a planned target into ``(folder, file name)``.

    ``folder`` is the directory part without the move root prefix (so it
    starts with the language folder); the root is ``move_base_dir(book)`` — the
    destination root when set, otherwise the book's scan folder. ``file name``
    is the base name.
    """
    if not target:
        return "", ""
    t = Path(target)
    filename = t.name
    folder = str(t.parent)
    if book is not None:
        from books.services.moves import move_base_dir

        base = str(move_base_dir(book)).rstrip("/\\")
        if folder == base:
            folder = ""
        elif folder.startswith(base + "/") or folder.startswith(base + "\\"):
            folder = folder[len(base) + 1 :]
    return folder, filename


def _split_sortname(sortname):
    """Split a ``"Last, First"`` sortname into ``(last_name, first_name)``."""
    sortname = sortname or ""
    if "," in sortname:
        last_name, first_name = sortname.split(",", 1)
    else:
        last_name = sortname
        first_name = ""
    return (last_name or "").strip(), (first_name or "").strip()


class CoverService:
    """Service class for handling book cover operations."""

    @staticmethod
    def get_cover_context(book, final_metadata):
        """Get cover context for template."""
        context = {}

        # Get cover path from first file if not in final metadata
        fallback_cover = ""
        if book.files.exists():
            first_file = book.files.first()
            fallback_cover = first_file.cover_path or ""

        context["primary_cover"] = final_metadata.final_cover_path or fallback_cover

        if context["primary_cover"] and not context["primary_cover"].startswith("http"):
            context["primary_cover_base64"] = encode_cover_to_base64(context["primary_cover"])
        else:
            context["primary_cover_base64"] = None

        context["book_cover_base64"] = encode_cover_to_base64(fallback_cover)
        return context

    @staticmethod
    def process_covers_for_book_list(books):
        """Process cover paths for a list of books."""
        processed = []

        for book in books:
            # Safely get cover path, handling books without finalmetadata
            try:
                final_cover = getattr(book.finalmetadata, "final_cover_path", "")
                # Get fallback from first file
                fallback_cover = ""
                if book.files.exists():
                    first_file = book.files.first()
                    fallback_cover = first_file.cover_path or ""
                cover_path = final_cover or fallback_cover
            except Exception:
                # Get fallback from first file
                fallback_cover = ""
                if book.files.exists():
                    first_file = book.files.first()
                    fallback_cover = first_file.cover_path or ""
                cover_path = fallback_cover

            is_url = str(cover_path).startswith("http")
            base64_image = encode_cover_to_base64(cover_path) if cover_path and not is_url else None

            processed.append(
                {
                    "book": book,
                    "cover_path": cover_path,
                    "cover_base64": base64_image,
                }
            )

        return processed


class FilePathService:
    """Service for handling file path operations."""

    @staticmethod
    def clean_filename(name):
        """Clean filename to be filesystem safe."""
        if name is None:
            return "Unknown"
        if name == "":
            return ""

        import re

        # Convert to string if not already
        cleaned = str(name)

        # Replace colon with dash
        cleaned = re.sub(r":", " - ", cleaned)

        # Replace slashes and other invalid characters with dashes
        cleaned = re.sub(r"[/\\<>*|?]", "-", cleaned)

        # Remove other invalid characters
        cleaned = re.sub(r"[\"!]", "", cleaned)

        # Replace multiple dashes with single dash
        cleaned = re.sub(r"-+", "-", cleaned)

        # Replace multiple spaces with single space
        cleaned = re.sub(r"\s+", " ", cleaned)

        # Trim and limit length
        cleaned = cleaned.strip()[:100]

        # Handle spaces-only input after trimming
        if not cleaned:
            return ""

        return cleaned if cleaned else "Unknown"

    @staticmethod
    def format_author_name(author_name):
        """Format author name as 'Last, First'."""
        if not author_name:
            return "Unknown Author"

        # Try to parse "First Last" format
        parts = author_name.strip().split()
        if len(parts) >= 2:
            first = " ".join(parts[:-1])
            last = parts[-1]
            return f"{last}, {first}"
        else:
            return author_name


class DashboardService:
    """Service for dashboard-related operations."""

    @staticmethod
    def get_dashboard_statistics():
        """Get dashboard statistics."""
        from django.db.models import Avg, Count, Q

        from books.models import Book, FinalMetadata

        # Get total book count from Book model, not FinalMetadata
        total_books = Book.objects.exclude(is_placeholder=True).count()

        metadata_stats = FinalMetadata.objects.select_related("book").aggregate(
            books_with_metadata=Count("book", filter=~Q(final_title="")),
            books_with_author=Count("book", filter=~Q(final_author="")),
            books_with_cover=Count("book", filter=Q(has_cover=True)),
            books_with_isbn=Count("book", filter=~Q(isbn="")),
            books_in_series=Count("book", filter=~Q(final_series="")),
            needs_review_count=Count("book", filter=Q(is_reviewed=False)),
            avg_confidence=Avg("overall_confidence"),
            avg_completeness=Avg("completeness_score"),
            high_confidence_count=Count("book", filter=Q(overall_confidence__gte=0.8)),
            medium_confidence_count=Count(
                "book",
                filter=Q(overall_confidence__gte=0.5, overall_confidence__lt=0.8),
            ),
            low_confidence_count=Count("book", filter=Q(overall_confidence__lt=0.5)),
        )

        # Add the correct total book count
        metadata_stats["total_books"] = total_books

        format_stats = (
            Book.objects.exclude(is_placeholder=True).values("files__file_format").annotate(count=Count("id")).filter(files__file_format__isnull=False).order_by("-count")
        )

        return metadata_stats, format_stats
