"""Folder scanning operations for ebook discovery.

This module handles scanning directories for ebook files, extracting
metadata from various formats, and managing book creation processes.
"""

import logging
import os
import traceback
import zipfile
from pathlib import Path

import rarfile

from django.conf import settings

from books.models import (
    AUDIOBOOK_FORMATS,
    COMIC_FORMATS,
    EBOOK_FORMATS,
    Book,
    BookFile,
    BookMetadata,
    BookSeries,
    BookTitle,
    DataSource,
    ScanStatus,
    Series,
)
from books.scanner.external import query_metadata_and_covers
from books.scanner.extractors import comic, epub, mobi, opf, pdf
from books.scanner.file_ops import OpfFolderIndex, find_cover_file, find_opf_file, get_file_format
from books.scanner.logging_helpers import log_scan_error, update_scan_progress
from books.scanner.parsing import parse_path_metadata
from books.scanner.resolver import resolve_final_metadata
from books.utils.author import attach_authors
from books.utils.cover_cache import CoverCache
from books.utils.safe_move.archive import ARCHIVE_FOLDER_NAME, roots_overlap
from books.utils.cover_extractor import (
    ArchiveCoverExtractor,
    CoverExtractionError,
    EPUBCoverExtractor,
    PDFCoverExtractor,
)

logger = logging.getLogger("books.scanner")


def _get_initial_scan_source():
    """Get or create the 'Initial Scan' DataSource."""
    source, created = DataSource.objects.get_or_create(name=DataSource.INITIAL_SCAN)
    return source


def _detect_and_extract_cover(file_path: str, file_format: str, cover_files: list) -> tuple:
    """
    Detect and extract cover from both external companions and internal sources.

    Priority:
    1. External companion file (highest priority)
    2. Internal cover (EPUBs, PDFs, archives)

    Args:
        file_path: Path to the book file
        file_format: File format (epub, pdf, cbz, etc.)
        cover_files: List of external companion cover files

    Returns:
        Tuple of (cover_path, cover_source_type, cover_internal_path, has_internal_cover)
        - cover_path: Path to external companion OR cached internal cover
        - cover_source_type: One of COVER_SOURCE_TYPES
        - cover_internal_path: Path within archive/EPUB (or None)
        - has_internal_cover: Boolean indicating if internal cover exists
    """
    # Check for external companion cover first (highest priority)
    external_cover = find_cover_file(file_path, cover_files)
    if external_cover:
        logger.info(f"Found external companion cover: {external_cover}")
        return external_cover, "external", None, False

    # No external cover, try to extract internal cover
    file_format_lower = file_format.lower()

    try:
        # EPUB files
        if file_format_lower == "epub":
            cover_data, internal_path = EPUBCoverExtractor.extract_cover(file_path)
            if cover_data and internal_path:
                # Cache the extracted cover
                success, cache_path = CoverCache.save_cover(file_path, cover_data, internal_path)
                if success:
                    logger.info(f"Extracted and cached EPUB cover: {internal_path}")
                    return cache_path, "epub_internal", internal_path, True
                else:
                    logger.warning(f"Failed to cache EPUB cover for {file_path}")

        # PDF files
        elif file_format_lower == "pdf":
            cover_data = PDFCoverExtractor.extract_cover(file_path)
            if cover_data:
                # Cache the extracted cover (no internal path for PDFs)
                success, cache_path = CoverCache.save_cover(file_path, cover_data, internal_path="page_1")
                if success:
                    logger.info("Extracted and cached PDF first page as cover")
                    return cache_path, "pdf_page", "page_1", True
                else:
                    logger.warning(f"Failed to cache PDF cover for {file_path}")

        # Comic archives (CBZ, CBR)
        elif file_format_lower in ["cbz", "cbr"]:
            cover_data, internal_path = ArchiveCoverExtractor.extract_cover(file_path)
            if cover_data and internal_path:
                # Cache the extracted cover
                success, cache_path = CoverCache.save_cover(file_path, cover_data, internal_path)
                if success:
                    logger.info(f"Extracted and cached archive cover: {internal_path}")
                    return cache_path, "archive_first", internal_path, True
                else:
                    logger.warning(f"Failed to cache archive cover for {file_path}")

    except CoverExtractionError as e:
        logger.warning(f"Cover extraction failed for {file_path}: {e}")
    except Exception as e:
        logger.error(f"Unexpected error extracting cover from {file_path}: {e}")

    # No cover found
    return None, None, None, False


def _get_book_file_path(book):
    """Helper function to get the file path from a book's primary file."""
    primary_file = book.primary_file
    return primary_file.file_path if primary_file else f"Book {book.id} (no file)"


def _get_or_create_book_by_path(file_path, scan_folder, file_format=None, file_size=None, content_type="ebook"):
    """
    Get or create a Book and BookFile by file path.

    If the book was previously soft-deleted, it will be reactivated.

    This replaces the old Book.get_or_create_by_path method.
    Returns (book, created) tuple like the old method.
    """
    from django.db import transaction
    from django.utils import timezone

    # Check if a BookFile with this path already exists
    existing_file = BookFile.objects.filter(file_path=file_path).select_related("book").first()
    if existing_file:
        book = existing_file.book

        # Reactivate the book if it was soft-deleted
        if book.deleted_at is not None:
            logger.info(f"[REACTIVATE] Reactivating previously deleted book: {file_path}")
            book.deleted_at = None
            book.is_available = True
            book.last_scanned = timezone.now()
            book.save(update_fields=["deleted_at", "is_available", "last_scanned"])

        return book, False

    # Create new Book and BookFile
    with transaction.atomic():
        if not file_format:
            file_format = get_file_format(file_path)

        # The folder's content_type is authoritative (set by the user).
        # Do NOT override it based on file extension.
        book = Book.objects.create(content_type=content_type, scan_folder=scan_folder)

        # Create the book file
        BookFile.objects.create(
            book=book,
            file_path=file_path,
            file_format=file_format or get_file_format(file_path),
            file_size=file_size or (os.path.getsize(file_path) if os.path.exists(file_path) else None),
        )

        return book, True


def scan_directory(
    directory,
    scan_folder,
    rescan=False,
    ebook_extensions=None,
    cover_extensions=None,
    scan_status=None,
    resume_from=None,
    enable_external_apis=True,
    ai_recognizer=None,
):
    # Refuse to scan a directory that overlaps the destination root in either
    # direction, reported the same way the archive root refusal is reported
    # (a raised ValueError, before anything is created).
    destination_root = getattr(settings, "DESTINATION_ROOT", None)
    if destination_root and roots_overlap(directory, destination_root):
        raise ValueError(f"refusing to scan: directory overlaps the destination root: {directory}")

    if not scan_status:
        scan_status, _ = ScanStatus.objects.get_or_create(id=1)

    # Use content-type specific extensions if none provided
    if ebook_extensions is None:
        ebook_extensions = scan_folder.get_extensions()

    scan_status.message = "Counting files..."
    scan_status.save()

    ebook_files, cover_files, opf_files = _collect_files(directory, ebook_extensions, cover_extensions)

    # Handle resume logic
    if resume_from:
        logger.info(f"Attempting to resume from: {resume_from}")

        # First, check for books that exist but need metadata completion
        incomplete_books = _find_incomplete_metadata_books(directory, scan_folder)

        if incomplete_books:
            logger.info(f"Found {len(incomplete_books)} books needing metadata completion")
            _complete_metadata_for_books(incomplete_books, scan_status)

        # Then handle file-based resume
        try:
            # Find the index of the file we should resume from
            resume_index = 0
            for i, file_path in enumerate(ebook_files):
                if file_path == resume_from:
                    # Start from the next file after the last processed one
                    resume_index = i + 1
                    break

            if resume_index > 0:
                logger.info(f"Resuming file processing from file #{resume_index + 1} out of {len(ebook_files)}")
                ebook_files = ebook_files[resume_index:]
            else:
                logger.info("Resume file not found in current directory, starting from beginning")
        except Exception as e:
            logger.warning(f"Error processing resume point: {e}. Starting from beginning.")

    # Use existing total_files from scan_status (set by the calling scanner)
    total_files = scan_status.total_files or len(ebook_files)

    # Update scan_status with total_files so progress tracking works correctly
    scan_status.total_files = total_files
    scan_status.save()

    logger.info(f"Processing {len(ebook_files)} files in {directory}")

    # One folder index per scan, built after resume slicing so it reflects the
    # final ebook list. Both find_opf_file call sites (book processing and orphan
    # handling) read through it instead of rescanning the lists once per ebook.
    opf_index = OpfFolderIndex(opf_files, ebook_files)

    # Phase 1 Enhancement: Use content-type specific processing if enabled
    try:
        from books.scanner.content_processing import process_files_by_type

        # Check if this folder should use content-type specific processing
        # Only use content-type processing for explicitly configured folders,
        # NOT for folders where auto-detection would incorrectly route PDFs as comics.
        if scan_folder.content_type in [
            "comics",
            "audiobooks",
        ]:
            logger.info(f"Using content-type specific processing for {scan_folder.content_type}")
            process_files_by_type(ebook_files, scan_folder, cover_files, opf_files, rescan, enable_external_apis=enable_external_apis, ai_recognizer=ai_recognizer, opf_index=opf_index)

            # Update progress for all files at once
            scan_status.processed_files += len(ebook_files)
            if ebook_files:
                scan_status.last_processed_file = ebook_files[-1]
            update_scan_progress(
                scan_status,
                scan_status.processed_files,
                total_files,
                "Content-type processing complete",
            )
        else:
            # Use original individual file processing for ebooks
            _process_files_individually(
                ebook_files,
                scan_folder,
                cover_files,
                opf_files,
                rescan,
                scan_status,
                total_files,
                enable_external_apis=enable_external_apis,
                ai_recognizer=ai_recognizer,
                opf_index=opf_index,
            )

    except ImportError:
        logger.info("Content-type processing not available, using standard processing")
        _process_files_individually(
            ebook_files,
            scan_folder,
            cover_files,
            opf_files,
            rescan,
            scan_status,
            total_files,
            enable_external_apis=enable_external_apis,
            ai_recognizer=ai_recognizer,
            opf_index=opf_index,
        )

    # Handle orphaned files at the end
    _handle_orphans(directory, cover_files, opf_files, ebook_files, scan_folder, opf_index=opf_index)

    # Mark books as deleted if their files no longer exist (rescan only)
    if rescan:
        _cleanup_missing_books(directory, scan_folder, ebook_files)


def _should_use_content_type_processing(ebook_files):
    """Determine if content-type specific processing should be used based on file types"""
    if not ebook_files:
        return False

    # Count file types
    comic_count = sum(1 for f in ebook_files if any(f.lower().endswith(f".{ext}") for ext in COMIC_FORMATS))
    audio_count = sum(1 for f in ebook_files if any(f.lower().endswith(f".{ext}") for ext in AUDIOBOOK_FORMATS))

    # Use content-type specific processing if majority are comics or audiobooks
    total_files = len(ebook_files)
    return (comic_count > total_files * 0.5) or (audio_count > total_files * 0.5)


def _process_files_individually(ebook_files, scan_folder, cover_files, opf_files, rescan, scan_status, total_files, enable_external_apis=True, ai_recognizer=None, opf_index=None):
    """Process files using the original individual approach"""
    for i, ebook_path in enumerate(ebook_files, 1):
        try:
            _process_book(ebook_path, scan_folder, cover_files, opf_files, rescan, enable_external_apis=enable_external_apis, ai_recognizer=ai_recognizer, ebook_files=ebook_files, opf_index=opf_index)

            # Update global progress tracking
            scan_status.processed_files += 1
            scan_status.last_processed_file = ebook_path

        except Exception as e:
            logger.error(f"[PROCESS_BOOK ERROR] {ebook_path}: {str(e)}")
            traceback.print_exc()
            log_scan_error(f"Failed to process: {str(e)}", ebook_path, scan_folder)

            # Still update progress even on error
            scan_status.processed_files += 1

        update_scan_progress(scan_status, scan_status.processed_files, total_files, Path(ebook_path).name)


def _find_incomplete_metadata_books(directory, scan_folder):
    """Find books in the directory that exist in DB but have incomplete metadata."""
    from books.models import Book, FinalMetadata

    # Get all books in this scan folder that don't have complete metadata
    incomplete_books = (
        Book.objects.filter(scan_folder=scan_folder, file_path__startswith=directory)
        .exclude(
            # Exclude books that have FinalMetadata (considered complete)
            id__in=FinalMetadata.objects.values_list("book_id", flat=True)
        )
        .exclude(
            # Exclude corrupted books
            is_corrupted=True
        )
    )

    logger.info(f"Found {incomplete_books.count()} books needing metadata completion in {directory}")
    return list(incomplete_books)


def _complete_metadata_for_books(books, scan_status):
    """Complete metadata collection for existing books."""
    total_incomplete = len(books)

    for i, book in enumerate(books, 1):
        try:
            logger.info(f"[METADATA COMPLETION] Processing book {book.id}: {book.primary_file.file_path if book.primary_file else 'No file'}")

            # Skip the file creation part, book already exists
            # Go straight to metadata collection steps

            try:
                from books.scanner.extractors.content_isbn import ensure_content_isbn

                ensure_content_isbn(book)
            except Exception as e:
                logger.warning(f"Content ISBN extraction failed: {str(e)}")

            logger.info(f"[METADATA and COVER CANDIDATES QUERY] Path: {book.primary_file.file_path if book.primary_file else 'No file'}")
            query_metadata_and_covers(book)

            try:
                logger.info(f"[FINAL METADATA RESOLVE] Path: {book.primary_file.file_path if book.primary_file else 'No file'}")
                resolve_final_metadata(book)
                logger.info(f"Completed metadata for book {book.id}")
            except Exception as e:
                logger.error(f"Final metadata resolution failed for {book.primary_file.file_path if book.primary_file else 'No file'}: {str(e)}")

        except Exception as e:
            logger.error(f"[METADATA COMPLETION ERROR] Book {book.id}: {str(e)}")
            traceback.print_exc()

        # Update progress
        scan_status.message = f"Completing metadata for book {book.id} ({i}/{total_incomplete})"
        scan_status.save()

        if i % 10 == 0:  # Log every 10 books
            logger.info(f"Completed metadata for {i}/{total_incomplete} books")


def discover_books_in_folder(directory, ebook_extensions=None, cover_extensions=None):
    """
    Discover all ebook files in a directory.

    Args:
        directory: Path to scan
        ebook_extensions: List of ebook extensions to look for (defaults to all supported formats)
        cover_extensions: List of cover file extensions

    Returns:
        List of ebook file paths found
    """
    if ebook_extensions is None:
        # Include all supported formats: ebooks, comics, and audiobooks
        # Use set union to avoid duplicates (PDF appears in both ebooks and comics)
        all_formats = set([f".{fmt}" for fmt in EBOOK_FORMATS] + [f".{fmt}" for fmt in COMIC_FORMATS] + [f".{fmt}" for fmt in AUDIOBOOK_FORMATS])
        ebook_extensions = sorted(list(all_formats))  # Sort for consistent output

    if cover_extensions is None:
        cover_extensions = [".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"]

    logger.info(f"[DISCOVER] Scanning directory: {directory}")
    logger.info(f"[DISCOVER] Looking for extensions: {ebook_extensions}")

    ebook_files, cover_files, opf_files = _collect_files(directory, ebook_extensions, cover_extensions)

    logger.info(f"[DISCOVER] Found {len(ebook_files)} ebook files")
    logger.info(f"[DISCOVER] Found {len(cover_files)} cover files")
    logger.info(f"[DISCOVER] Found {len(opf_files)} OPF files")

    return ebook_files


def _collect_files(directory, ebook_exts, cover_exts):
    destination_root = getattr(settings, "DESTINATION_ROOT", None)
    dest_resolved = Path(destination_root).resolve() if destination_root else None
    ebook_files, cover_files, opf_files = [], [], []
    for root, dirs, files in os.walk(directory):
        # Never enumerate the archive mirror directory or the destination root.
        dirs[:] = [d for d in dirs if d != ARCHIVE_FOLDER_NAME]
        if dest_resolved is not None:
            dirs[:] = [d for d in dirs if (Path(root) / d).resolve() != dest_resolved]
        for file in files:
            file_path = os.path.join(root, file)
            ext = Path(file).suffix.lower()
            if ebook_exts and ext in ebook_exts:
                ebook_files.append(file_path)
            elif cover_exts and ext in cover_exts and "cover" in file.lower():
                cover_files.append(file_path)
            elif ext == ".opf":
                opf_files.append(file_path)
    return ebook_files, cover_files, opf_files


def _process_book(file_path, scan_folder, cover_files, opf_files, rescan=False, enable_external_apis=True, ai_recognizer=None, ebook_files=None, opf_index=None):
    book, created = _get_or_create_book_by_path(
        file_path=file_path,
        scan_folder=scan_folder,
        file_format=get_file_format(file_path),
        file_size=os.path.getsize(file_path) if os.path.exists(file_path) else None,
    )
    if not created and not rescan:
        return

    # Update the BookFile with cover and OPF paths
    primary_file = book.primary_file
    if primary_file:
        # Detect and extract cover (external or internal)
        cover_path, cover_source_type, cover_internal_path, has_internal_cover = _detect_and_extract_cover(file_path, primary_file.file_format, cover_files)

        primary_file.cover_path = cover_path or ""
        primary_file.cover_source_type = cover_source_type or "external"
        primary_file.cover_internal_path = cover_internal_path or ""
        primary_file.has_internal_cover = has_internal_cover

        primary_file.opf_path = find_opf_file(file_path, opf_files, ebook_files, index=opf_index) or ""
        primary_file.save()

    logger.info(f"[FILENAME PARSE] Path: {file_path}")
    _extract_filename_metadata(book, ai_recognizer=ai_recognizer)

    try:
        _extract_internal_metadata(book, enable_external_apis=enable_external_apis)
    except Exception as e:
        logger.warning(f"Internal metadata extraction failed: {str(e)}")
        book.is_corrupted = True
        book.save()

    # Skip ISBN scanning for comic books (comics don't typically have ISBNs)
    # Use the book's content_type (set by the folder), not file extension
    is_comic = book.content_type == "comic"

    if not is_comic:
        logger.info(f"[CONTENT ISBN SCAN] Path: {book.primary_file.file_path if book.primary_file else 'No file'}")
        try:
            from books.scanner.extractors.content_isbn import ensure_content_isbn

            ensure_content_isbn(book)
        except Exception as e:
            logger.warning(f"Content ISBN extraction failed: {str(e)}")

    # Language text slices (PDF text layer / EPUB chapters) for detection. One
    # extraction per book per scan; no OCR. Runs after content-ISBN, before
    # final resolution, so detect_language can vote on real file text.
    text_slices = None
    if not is_comic:
        try:
            from books.scanner.extractors.text_slices import extract_text_slices

            text_slices = extract_text_slices(file_path)
        except Exception as e:
            logger.warning(
                f"Language text-slice extraction failed ({type(e).__name__}): {e}"
            )

    logger.info(f"[OPF PARSE] Path: {book.primary_file.file_path if book.primary_file else 'No file'}")
    if book.primary_file and book.primary_file.opf_path:
        try:
            opf.extract(book)
        except Exception as e:
            logger.warning(f"OPF file reading failed: {str(e)}")
            book.is_corrupted = True
            book.save()

    # Skip external metadata queries for comic books and local-only (quick) scans
    if not is_comic and enable_external_apis:
        logger.info(f"[METADATA and COVER CANDIDATES QUERY] Path: {book.primary_file.file_path if book.primary_file else 'No file'}")
        query_metadata_and_covers(book)
    elif is_comic:
        logger.info(f"[SKIPPING EXTERNAL QUERIES] Comic book detected: {book.primary_file.file_path if book.primary_file else 'No file'}")
    else:
        logger.info(f"[SKIPPING EXTERNAL QUERIES] External APIs disabled (quick scan): {book.primary_file.file_path if book.primary_file else 'No file'}")

    try:
        logger.info(f"[FINAL METADATA RESOLVE] Path: {book.primary_file.file_path if book.primary_file else 'No file'}")
        resolve_final_metadata(book, text_slices=text_slices)
    except Exception as e:
        logger.error(f"Final metadata resolution failed for {book.primary_file.file_path if book.primary_file else 'No file'}: {str(e)}")
        # Optionally create a minimal FinalMetadata record here
        # final_metadata, created = FinalMetadata.objects.get_or_create(book=book)
        #   if created:
        #       final_metadata.save()

    logger.info(f"Processed: {Path(file_path).name}")


def _extract_filename_metadata(book, ai_recognizer=None):
    source = _get_initial_scan_source()

    # Use comic-specific parsing for comic books. The content type (set by the
    # scan folder) is authoritative: a PDF is both a comic and an ebook format,
    # so the file extension alone must not route an ebook PDF through the comic
    # parser, which cannot split "Last, First - Title (Year)" and would pull
    # the author from the enclosing folder instead of the filename.
    is_comic = book.content_type == "comic"
    if is_comic:
        from books.scanner.parsing import parse_comic_metadata

        parsed = parse_comic_metadata(book.primary_file.file_path)
    elif ai_recognizer is not None:
        from books.scanner.parsing import parse_path_metadata_with_ai

        parsed = parse_path_metadata_with_ai(book.primary_file.file_path if book.primary_file else "", ai_recognizer)
    else:
        parsed = parse_path_metadata(book.primary_file.file_path if book.primary_file else "")

    # Debug output for filename parsing
    logger.info(f"[FILENAME PARSE] Parsed title: {parsed.get('title')}")
    logger.info(f"[FILENAME PARSE] Parsed authors: {parsed.get('authors')}")
    logger.info(f"[FILENAME PARSE] Parsed series: {parsed.get('series')} (#{parsed.get('series_number')})")

    if parsed.get("title"):
        # Store the parsed title as the active title, and demote the raw-
        # filename seed (a title equal to the file's stem) to inactive when it
        # differs, so resolve_final_metadata resolves the parsed title rather
        # than the raw filename. Both the reactivation and the demotion are
        # scoped to the Initial Scan source so a title a reviewer deactivated
        # (or an embedded/external title that happens to equal the stem) is
        # never touched.
        BookTitle.objects.get_or_create(
            book=book,
            title=parsed["title"],
            source=source,
            defaults={"confidence": source.trust_level, "is_active": True},
        )
        BookTitle.objects.filter(book=book, title=parsed["title"], source=source).update(is_active=True)

        if book.primary_file:
            raw_stem = os.path.splitext(os.path.basename(book.primary_file.file_path))[0]
            if raw_stem != parsed["title"]:
                BookTitle.objects.filter(book=book, title=raw_stem, source=source, is_active=True).update(is_active=False)

    # Persist the publication year parsed from the filename so it is not
    # silently dropped. update_or_create keeps a single row and updates it when
    # the parsed year changes on a rescan (a renamed file).
    if parsed.get("publication_year") is not None:
        BookMetadata.objects.update_or_create(
            book=book,
            field_name="publication_year",
            source=source,
            defaults={
                "field_value": str(parsed["publication_year"]),
                "confidence": source.trust_level,
                "is_active": True,
            },
        )

    raw_names = parsed.get("authors", [])[:3]
    attach_authors(book, raw_names, source, confidence=source.trust_level)

    if parsed.get("series"):
        series_obj, _ = Series.objects.get_or_create(name=parsed["series"])
        obj, created = BookSeries.objects.get_or_create(
            book=book,
            series=series_obj,
            source=source,
            defaults={
                "series_number": parsed.get("series_number", ""),
                "confidence": 0.5,
            },
        )
        if not created and not obj.series_number and parsed.get("series_number"):
            obj.series_number = parsed["series_number"]
            obj.save()


def _extract_internal_metadata(book, enable_external_apis=True):
    fmt = book.primary_file.file_format.lower() if book.primary_file else ""
    extractor = None

    try:
        if fmt == "epub":
            if not zipfile.is_zipfile(book.primary_file.file_path):
                raise ValueError("EPUB file is not a valid ZIP archive.")
            extractor = epub.extract

        elif fmt == "pdf":
            extractor = pdf.extract

        elif fmt in ["mobi", "azw", "azw3"]:
            extractor = mobi.extract

        elif fmt == "cbr":
            if not rarfile.is_rarfile(book.primary_file.file_path):
                raise ValueError("CBR file is not a valid RAR archive.")
            extractor = lambda b: comic.extract_cbr(b, enable_external_apis=enable_external_apis)

        elif fmt == "cbz":
            if not zipfile.is_zipfile(book.primary_file.file_path):
                raise ValueError("CBZ file is not a valid ZIP archive.")
            extractor = lambda b: comic.extract_cbz(b, enable_external_apis=enable_external_apis)

        elif fmt in ["cb7", "cbt"]:
            # CB7 (7-Zip) and CBT (TAR) comic formats are not yet supported
            logger.info(f"[SKIPPED] Comic format {fmt.upper()} not yet supported for metadata extraction: {book.file_path}")
            return

        else:
            logger.info(f"[SKIPPED] No extractor available for format: {fmt}")
            return

        if extractor:
            result = extractor(book)
            if not result:
                logger.warning(f"[WARNING] No metadata extracted from {book.file_path}")

    except Exception as e:
        logger.warning(f"[CORRUPT FILE DETECTED] {fmt.upper()} extract failed for {book.file_path}: {e}")
        book.is_corrupted = True
        book.save()


def _cleanup_missing_books(directory, scan_folder, found_files):
    """
    Mark books as deleted if their files no longer exist during a rescan.
    Reactivate books if their files are found again.

    Args:
        directory: The directory being scanned
        scan_folder: The ScanFolder being scanned
        found_files: List of file paths actually found during this scan
    """
    from django.utils import timezone

    # Get all files that were found in this scan
    found_file_paths = set(found_files)

    # Get all BookFiles in this scan_folder that are in this directory
    existing_files = BookFile.objects.filter(book__scan_folder=scan_folder, file_path__startswith=directory).select_related("book")

    marked_as_deleted = 0
    reactivated = 0

    for book_file in existing_files:
        book = book_file.book
        file_exists = os.path.exists(book_file.file_path)
        file_was_found = book_file.file_path in found_file_paths

        # Check if file exists on disk
        if not file_exists and not file_was_found:
            # File is missing - mark book as deleted if not already deleted
            if book.deleted_at is None:
                logger.info(f"[CLEANUP] Marking book as deleted (file not found): {book_file.file_path}")
                book.soft_delete()
                marked_as_deleted += 1
        else:
            # File exists - reactivate book if it was previously deleted
            if book.deleted_at is not None:
                logger.info(f"[CLEANUP] Reactivating book (file found again): {book_file.file_path}")
                book.deleted_at = None
                book.is_available = True
                book.last_scanned = timezone.now()
                book.save(update_fields=["deleted_at", "is_available", "last_scanned"])
                reactivated += 1

    if marked_as_deleted > 0:
        logger.info(f"[CLEANUP] Marked {marked_as_deleted} books as deleted (files not found)")
    if reactivated > 0:
        logger.info(f"[CLEANUP] Reactivated {reactivated} books (files found again)")


def _handle_orphans(directory, cover_files, opf_files, ebook_files, scan_folder, opf_index=None):
    # An OPF is an orphan when no ebook claims it via find_opf_file. Before the
    # matching rule tightened, an OPF in a folder with any ebooks was claimed by
    # the first book of that folder, so a stray OPF among several ebooks was
    # silently dropped instead of being orphaned. Now every OPF that no ebook
    # matches becomes a placeholder book, exactly like an OPF that never matched.
    claimed = set()
    for ebook_path in ebook_files:
        match = find_opf_file(ebook_path, opf_files, ebook_files, index=opf_index)
        if match:
            claimed.add(match)

    for opf_file in opf_files:
        if opf_file not in claimed:
            log_scan_error(
                "OPF companion is ambiguous or has no matching filename; review required",
                opf_file,
                scan_folder,
            )
            _create_placeholder_book(opf_file, scan_folder)


def _create_placeholder_book(file_path, scan_folder):
    try:
        book, created = _get_or_create_book_by_path(file_path=file_path, scan_folder=scan_folder, file_format="placeholder")
        if created:
            book.is_placeholder = True
            book.save()

            # Set OPF path on the BookFile
            primary_file = book.primary_file
            if primary_file:
                primary_file.opf_path = file_path
                primary_file.save()

            opf.extract(book)
            resolve_final_metadata(book)

            logger.info(f"Created placeholder for orphan OPF file: {file_path}")
    except Exception as e:
        logger.error(f"Error creating placeholder for {file_path}: {e}")


def create_book_from_file(file_path, scan_folder):
    """
    Create a book record from a file path.

    Args:
        file_path: Path to the ebook file
        scan_folder: ScanFolder object

    Returns:
        Book object or None if creation failed
    """
    try:
        book, created = _get_or_create_book_by_path(
            file_path=file_path,
            scan_folder=scan_folder,
            file_format=get_file_format(file_path),
            file_size=os.path.getsize(file_path) if os.path.exists(file_path) else None,
        )

        if created:
            logger.info(f"[CREATE BOOK] Created new book record: {file_path}")
            # Extract filename metadata
            _extract_filename_metadata(book)
        else:
            logger.debug(f"[CREATE BOOK] Book already exists: {file_path}")

        return book

    except Exception as e:
        logger.error(f"[CREATE BOOK ERROR] Failed to create book from {file_path}: {e}")
        return None


def extract_internal_metadata(book):
    """
    Extract internal metadata from a book file.

    Args:
        book: Book object

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        logger.info(f"[INTERNAL METADATA] Processing: {book.file_path}")
        _extract_internal_metadata(book)
        return True
    except Exception as e:
        logger.error(f"[INTERNAL METADATA ERROR] Failed for {book.file_path}: {e}")
        book.is_corrupted = True
        book.save()
        return False


def query_external_metadata(book):
    """
    Query external APIs for book metadata and covers.

    Args:
        book: Book object

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        # Skip external queries for comic books
        is_comic = book.file_format.lower() in COMIC_FORMATS
        if is_comic:
            logger.info(f"[EXTERNAL METADATA] Skipping external queries for comic: {book.file_path}")
            return True

        try:
            from books.scanner.extractors.content_isbn import ensure_content_isbn

            ensure_content_isbn(book)
        except Exception as e:
            logger.warning(f"Content ISBN extraction failed for {book.file_path}: {e}")

        logger.info(f"[EXTERNAL METADATA] Querying external APIs: {book.file_path}")
        query_metadata_and_covers(book)

        # Resolve final metadata
        resolve_final_metadata(book)

        return True
    except Exception as e:
        logger.error(f"[EXTERNAL METADATA ERROR] Failed for {book.file_path}: {e}")
        return False
