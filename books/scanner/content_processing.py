"""
Content-type specific scanner processing
Integrates file grouping algorithms with the scanner to create Comics and Audiobooks
"""

import logging
import os
from pathlib import Path
from typing import List

from books.models import (
    AUDIOBOOK_FORMATS,
    COMIC_FORMATS,
    EBOOK_FORMATS,
    Book,
    BookFile,
    DataSource,
    ScanFolder,
)
from books.scanner.file_ops import get_file_format
from books.scanner.grouping import AudiobookFileGrouper, ComicFileGrouper
from books.scanner.resolver import resolve_final_metadata
from books.utils.cover_cache import CoverCache
from books.utils.cover_extractor import (
    ArchiveCoverExtractor,
    CoverExtractionError,
)

logger = logging.getLogger("books.scanner")


def _get_or_create_comic_book_by_path(file_path, scan_folder, fallback_title):
    """Get or create a comic Book by file path (one book per file).

    Uses the existing _get_or_create_book_by_path from folder.py which
    ensures each unique file path gets its own Book record.
    """
    from books.scanner.folder import _get_or_create_book_by_path

    return _get_or_create_book_by_path(
        file_path=file_path,
        scan_folder=scan_folder,
        content_type="comic",
    )


def _apply_comic_filename_metadata(book, file_path):
    """Apply filename-based metadata parsing to a comic book.

    Uses parse_comic_metadata to extract proper title, series, authors,
    and series number from the filename, overriding the generic ComicGrouper title.
    """
    try:
        from books.models import BookTitle
        from books.scanner.folder import _get_initial_scan_source
        from books.scanner.parsing import parse_comic_metadata
        from books.utils.author import attach_authors

        parsed = parse_comic_metadata(file_path)
        source = _get_initial_scan_source()

        if parsed.get("title"):
            # Deactivate the generic ComicGrouper title and create the real one
            BookTitle.objects.filter(book=book, is_active=True).update(is_active=False)
            BookTitle.objects.create(
                book=book,
                title=parsed["title"],
                source=source,
                confidence=source.trust_level,
                is_active=True,
            )
            logger.info(f"[COMIC PARSE] Title: {parsed['title']}")

        if parsed.get("series"):
            from books.models import BookSeries, Series

            series_obj, _ = Series.objects.get_or_create(name=parsed["series"])
            BookSeries.objects.update_or_create(
                book=book,
                series=series_obj,
                source=source,
                defaults={
                    "series_number": str(parsed.get("series_number", "")),
                    "confidence": 0.6,
                    "is_active": True,
                },
            )
            logger.info(f"[COMIC PARSE] Series: {parsed['series']} #{parsed.get('series_number')}")

        if parsed.get("authors"):
            attach_authors(book, parsed["authors"], source, confidence=source.trust_level)
            logger.info(f"[COMIC PARSE] Authors: {parsed['authors']}")

    except Exception as e:
        logger.warning(f"[COMIC PARSE] Failed to parse comic metadata from {file_path}: {e}")


def _get_file_scanner_source():
    """Get or create the file_scanner DataSource object"""
    source, _ = DataSource.objects.get_or_create(name="file_scanner", defaults={"priority": 1})
    return source


def process_files_by_content_type(
    file_paths: List[str],
    scan_folder: ScanFolder,
    cover_files: List[str],
    opf_files: List[str],
    rescan: bool = False,
    enable_external_apis: bool = True,
    opf_index=None,
):
    """
    Process files using content-type specific logic
    This is the new Phase 1 processing function
    """
    content_type = scan_folder.content_type

    logger.info(f"Processing {len(file_paths)} files as {content_type}")

    if content_type == "comics":
        _process_comic_files(file_paths, scan_folder, cover_files, opf_files, rescan)
    elif content_type == "audiobooks":
        _process_audiobook_files(file_paths, scan_folder, cover_files, opf_files, rescan, enable_external_apis=enable_external_apis)
    else:
        # For ebooks, process individually (existing behavior)
        for file_path in file_paths:
            _process_individual_ebook(file_path, scan_folder, cover_files, opf_files, rescan, enable_external_apis=enable_external_apis, ebook_files=file_paths, opf_index=opf_index)


def _process_comic_files(
    file_paths: List[str],
    scan_folder: ScanFolder,
    cover_files: List[str],
    opf_files: List[str],
    rescan: bool,
):
    """Process comic files by grouping them into issues"""

    # Group files by series
    comic_grouper = ComicFileGrouper()
    comic_groups = comic_grouper.group_files(file_paths)

    logger.info(f"Found {len(comic_groups)} comic series in {len(file_paths)} files")

    for series_name, issue_files in comic_groups.items():
        logger.info(f"Processing comic series: {series_name} ({len(issue_files)} issues)")

        # Process each issue file as a separate Book (content_type='comic')
        for issue_file in issue_files:
            _process_comic_issue(
                issue_file,
                series_name,
                comic_grouper,
                cover_files,
                opf_files,
                rescan,
                scan_folder,
            )


def _process_comic_issue(
    file_path: str,
    series_name: str,
    comic_grouper: ComicFileGrouper,
    cover_files: List[str],
    opf_files: List[str],
    rescan: bool,
    scan_folder: ScanFolder,
):
    """Process a single comic issue file using unified Book + BookFile architecture"""

    # Extract issue information
    issue_info = comic_grouper.extract_issue_info(file_path, series_name)

    # Create issue title (series name + issue number)
    issue_number = issue_info.get("issue_number", "1")
    issue_title = f"{series_name} #{issue_number}"

    # Get or create the Book by file path (one book per file, not per series)
    book, created = _get_or_create_comic_book_by_path(file_path, scan_folder, issue_title)

    if created:
        logger.info(f"Created comic issue: {issue_title}")
    else:
        logger.info(f"Found existing comic issue: {issue_title}")

    # Always apply filename metadata parsing (not just on creation)
    # This fixes titles for books from previous incomplete scans
    _apply_comic_filename_metadata(book, file_path)

    # Get or create the BookFile
    book_file, file_created = BookFile.objects.get_or_create(
        book=book,
        file_path=file_path,
        defaults={
            "file_format": get_file_format(file_path),
            "file_size": os.path.getsize(file_path),
        },
    )

    if file_created:
        logger.info(f"Created BookFile for: {issue_title}")
    elif rescan:
        # Update file info on rescan
        book_file.file_size = os.path.getsize(file_path)
        book_file.file_format = get_file_format(file_path)
        book_file.save()
        logger.info(f"Updated BookFile for: {issue_title}")

    # Store comic-specific metadata
    _store_comic_metadata(book, issue_info)

    # Detect and extract cover (external or internal from archive)
    from books.scanner.file_ops import find_cover_file

    # Check for external companion cover first
    cover_path = find_cover_file(file_path, cover_files)

    if cover_path:
        # External companion cover found
        book_file.cover_path = cover_path
        book_file.cover_source_type = "external"
        book_file.cover_internal_path = ""
        book_file.has_internal_cover = False
    else:
        # Try to extract first image from archive as cover
        try:
            cover_data, internal_path = ArchiveCoverExtractor.extract_cover(file_path)
            if cover_data and internal_path:
                # Cache the extracted cover
                success, cache_path = CoverCache.save_cover(file_path, cover_data, internal_path)
                if success:
                    logger.info(f"Extracted and cached comic cover: {internal_path}")
                    book_file.cover_path = cache_path
                    book_file.cover_source_type = "archive_first"
                    book_file.cover_internal_path = internal_path
                    book_file.has_internal_cover = True
        except CoverExtractionError as e:
            logger.warning(f"Failed to extract comic cover from {file_path}: {e}")

    # Ensure cover_source_type is always set before save (MySQL NOT NULL constraint)
    if not book_file.cover_source_type:
        book_file.cover_source_type = "external"
        book_file.has_internal_cover = False

    book_file.save()

    # Resolve final metadata so comics get a FinalMetadata row (title, series,
    # volume, year, cover) exactly like the ebook path does.
    try:
        resolve_final_metadata(book)
    except Exception:
        logger.exception("Final metadata resolution failed for comic: %s", file_path)


def _store_comic_metadata(book: Book, issue_info: dict):
    """Store comic-specific metadata using the BookMetadata system"""
    from books.models import STANDARD_METADATA_FIELDS, BookMetadata

    # Store issue number
    if issue_info.get("issue_number"):
        BookMetadata.objects.update_or_create(
            book=book,
            field_name=STANDARD_METADATA_FIELDS["issue_number"],
            defaults={
                "field_value": str(issue_info["issue_number"]),
                "source": _get_file_scanner_source(),
                "confidence": 0.8,
            },
        )

    # Store volume
    if issue_info.get("volume"):
        BookMetadata.objects.update_or_create(
            book=book,
            field_name=STANDARD_METADATA_FIELDS["volume"],
            defaults={
                "field_value": str(issue_info["volume"]),
                "source": _get_file_scanner_source(),
                "confidence": 0.8,
            },
        )

    # Store year
    if issue_info.get("year"):
        BookMetadata.objects.update_or_create(
            book=book,
            field_name=STANDARD_METADATA_FIELDS["publication_year"],
            defaults={
                "field_value": str(issue_info["year"]),
                "source": _get_file_scanner_source(),
                "confidence": 0.8,
            },
        )


def _process_audiobook_files(
    file_paths: List[str],
    scan_folder: ScanFolder,
    cover_files: List[str],
    opf_files: List[str],
    rescan: bool,
    enable_external_apis: bool = True,
):
    """Process audiobook files by grouping them into audiobooks using unified Book + BookFile architecture"""

    # Group files by audiobook
    audiobook_grouper = AudiobookFileGrouper()
    audiobook_groups = audiobook_grouper.group_files(file_paths)

    logger.info(f"Found {len(audiobook_groups)} audiobooks in {len(file_paths)} files")

    for book_key, audio_files in audiobook_groups.items():
        logger.info(f"Processing audiobook: {book_key} ({len(audio_files)} files)")

        # Get or create the Book (audiobook)
        book = Book.find_by_title(book_key, content_type="audiobook")
        if book:
            created = False
        else:
            book = Book.create_with_title(
                title=book_key,
                content_type="audiobook",
                scan_folder=scan_folder,
            )
            created = True

        if created:
            logger.info(f"Created new audiobook: {book_key}")
        else:
            logger.info(f"Found existing audiobook: {book_key}")

        # Process each audio file
        total_duration = 0
        total_size = 0
        for audio_file in audio_files:
            duration, size = _process_audiobook_file(audio_file, book, audiobook_grouper, cover_files, opf_files, rescan)
            total_duration += duration or 0
            total_size += size or 0

        # Store total duration and size as metadata
        _store_audiobook_totals(book, total_duration, total_size)
        logger.info(f"Updated audiobook totals: {total_duration}s, {total_size} bytes")

        # Query external metadata for this audiobook (once per audiobook, not per file)
        if (created or rescan) and enable_external_apis:  # Only query for new audiobooks or during rescan
            _query_audiobook_external_metadata(book)


def _process_audiobook_file(
    file_path: str,
    book: Book,
    audiobook_grouper: AudiobookFileGrouper,
    cover_files: List[str],
    opf_files: List[str],
    rescan: bool,
) -> tuple:
    """Process a single audiobook file using unified BookFile architecture, returns (duration_seconds, file_size_bytes)"""

    # Extract file information
    file_info = audiobook_grouper.extract_file_info(file_path, book.title)

    # Get or create the BookFile
    book_file, created = BookFile.objects.get_or_create(
        book=book,
        file_path=file_path,
        defaults={
            "file_format": get_file_format(file_path),
            "file_size": os.path.getsize(file_path),
            "chapter_number": file_info.get("chapter_number"),
            "track_number": file_info.get("track_number"),
            "chapter_title": file_info.get("chapter_title") or f'Chapter {file_info.get("chapter_number", "")}',
            "duration_seconds": 0,  # Will be extracted from file metadata
        },
    )

    if created:
        logger.info(f"Created audiobook file: {book.title} - Chapter {file_info.get('chapter_number', 'Unknown')}")
    elif rescan:
        # Update file info on rescan
        book_file.file_size = os.path.getsize(file_path)
        book_file.file_format = get_file_format(file_path)
        book_file.save()
        logger.info(f"Updated audiobook file: {book.title} - Chapter {file_info.get('chapter_number', 'Unknown')}")

    # Try to extract duration from audio metadata
    try:
        duration = _extract_audio_duration(file_path)
        if duration:
            book_file.duration_seconds = duration
            book_file.save()
    except Exception as e:
        logger.warning(f"Could not extract duration from {file_path}: {e}")

    return book_file.duration_seconds or 0, book_file.file_size or 0


def _store_audiobook_totals(book: Book, total_duration: int, total_size: int):
    """Store audiobook total duration and size as metadata"""
    from books.models import BookMetadata

    # Store total duration
    BookMetadata.objects.update_or_create(
        book=book,
        field_name="total_duration_seconds",
        defaults={
            "field_value": str(total_duration),
            "source": _get_file_scanner_source(),
            "confidence": 0.9,
        },
    )

    # Store total size
    BookMetadata.objects.update_or_create(
        book=book,
        field_name="total_size_bytes",
        defaults={
            "field_value": str(total_size),
            "source": _get_file_scanner_source(),
            "confidence": 0.9,
        },
    )


def _extract_audio_duration(file_path: str) -> int:
    """Extract duration from audio file metadata (in seconds)"""
    try:
        # Try using mutagen for audio metadata
        from mutagen import File

        audio_file = File(file_path)
        if audio_file and hasattr(audio_file, "info"):
            return int(audio_file.info.length)
    except ImportError:
        logger.warning("Mutagen not available for audio duration extraction")
    except Exception as e:
        logger.warning(f"Error extracting duration from {file_path}: {e}")

    return 0


def _process_individual_ebook(
    file_path: str,
    scan_folder: ScanFolder,
    cover_files: List[str],
    opf_files: List[str],
    rescan: bool,
    enable_external_apis: bool = True,
    ai_recognizer=None,
    ebook_files: List[str] = None,
    opf_index=None,
):
    """Process individual ebook file (existing behavior for ebooks)"""
    # Import the original processing function
    from books.scanner.folder import _process_book

    # Use the existing book processing logic for ebooks
    _process_book(file_path, scan_folder, cover_files, opf_files, rescan, enable_external_apis=enable_external_apis, ai_recognizer=ai_recognizer, ebook_files=ebook_files, opf_index=opf_index)


def detect_content_type_from_files(file_paths: List[str]) -> str:
    """
    Auto-detect content type based on file extensions
    This can be used when scan folder content_type is not set
    """
    if not file_paths:
        return "ebooks"  # default

    comic_count = 0
    audio_count = 0
    ebook_count = 0

    for file_path in file_paths:
        ext = Path(file_path).suffix.lower().lstrip(".")

        if ext in COMIC_FORMATS:
            comic_count += 1
        elif ext in AUDIOBOOK_FORMATS:
            audio_count += 1
        elif ext in EBOOK_FORMATS:
            ebook_count += 1

    # Determine majority content type
    if comic_count > audio_count and comic_count > ebook_count:
        return "comics"
    elif audio_count > comic_count and audio_count > ebook_count:
        return "audiobooks"
    else:
        return "ebooks"


# Integration hook for the existing scanner
def process_files_by_type(
    file_paths: List[str],
    scan_folder: ScanFolder,
    cover_files: List[str],
    opf_files: List[str],
    rescan: bool = False,
    enable_external_apis: bool = True,
    ai_recognizer=None,
    opf_index=None,
):
    """
    Content-type specific file processing that routes to appropriate processors
    This function can replace the file processing loop in scan_directory
    """

    # Check if scan_folder has a specific content_type set
    if scan_folder.content_type and scan_folder.content_type != "ebooks":
        # Use content-type specific processing
        process_files_by_content_type(
            file_paths,
            scan_folder,
            cover_files,
            opf_files,
            rescan,
            enable_external_apis=enable_external_apis,
            opf_index=opf_index,
        )
    else:
        # Auto-detect or fall back to individual processing
        detected_type = detect_content_type_from_files(file_paths)

        if detected_type == "comics":
            logger.info(f"Auto-detected comics in folder {scan_folder.path}")
            _process_comic_files(file_paths, scan_folder, cover_files, opf_files, rescan)
        elif detected_type == "audiobooks":
            logger.info(f"Auto-detected audiobooks in folder {scan_folder.path}")
            _process_audiobook_files(file_paths, scan_folder, cover_files, opf_files, rescan, enable_external_apis=enable_external_apis)
        else:
            # Process as individual ebooks
            for file_path in file_paths:
                _process_individual_ebook(file_path, scan_folder, cover_files, opf_files, rescan, enable_external_apis=enable_external_apis, ai_recognizer=ai_recognizer, ebook_files=file_paths, opf_index=opf_index)


def _query_audiobook_external_metadata(book):
    """Query external metadata for an audiobook using its title and author"""
    try:
        # Skip if no title available
        if not book.title or book.title.strip() == "":
            logger.info(f"[AUDIOBOOK EXTERNAL] Skipping external query - no title: {book.id}")
            return

        # Get author from book metadata if available
        author = None
        try:
            author_relation = book.author_relationships.filter(is_active=True).first()
            if author_relation:
                author = author_relation.author.name
        except Exception:
            author = None

        # Create a cache key to prevent duplicate queries for the same audiobook
        from books.utils.cache_key import make_cache_key

        cache_key = f"audiobook_external_metadata:{make_cache_key(book.title, author or 'unknown')}"

        from django.core.cache import cache

        if cache.get(cache_key):
            logger.info(f"[AUDIOBOOK EXTERNAL] Cache hit for: {book.title}")
            return

        logger.info(f"[AUDIOBOOK EXTERNAL] Querying external metadata for: {book.title} by {author or 'unknown'}")

        # Query external APIs using the book's title and author
        from books.scanner.external import query_metadata_and_covers_with_terms

        # Get ISBN from book metadata if available
        isbn = None
        try:
            isbn_metadata = book.metadata.filter(field_name="isbn", is_active=True).first()
            if isbn_metadata:
                isbn = isbn_metadata.field_value
        except Exception:
            isbn = None

        query_metadata_and_covers_with_terms(book, search_title=book.title, search_author=author, search_isbn=isbn)

        logger.info(f"[AUDIOBOOK EXTERNAL] Completed external metadata query for: {book.title}")

        # Cache that we've processed this audiobook to prevent duplicates
        cache.set(cache_key, True, timeout=3600 * 24)  # Cache for 24 hours

    except Exception as e:
        logger.error(f"[AUDIOBOOK EXTERNAL ERROR] Failed for book {book.id}: {e}")
        import traceback

        traceback.print_exc()


# Test function
def test_content_processing():
    """Test the content-type processing with sample data"""
    import os

    import django

    # Setup Django
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ebook_manager.settings")
    django.setup()

    # Create test files
    test_comic_files = [
        "/test/comics/Batman #001.cbr",
        "/test/comics/Batman #002.cbr",
        "/test/comics/Spider-Man Vol 1 #001.cbz",
    ]

    test_audio_files = [
        "/test/audiobooks/Book Title/Chapter 01.mp3",
        "/test/audiobooks/Book Title/Chapter 02.mp3",
    ]

    # Test content type detection
    comic_type = detect_content_type_from_files(test_comic_files)
    audio_type = detect_content_type_from_files(test_audio_files)

    print(f"Detected comic type: {comic_type}")
    print(f"Detected audio type: {audio_type}")


if __name__ == "__main__":
    test_content_processing()
