"""Background scanning implementation using Django-RQ.

This module provides background job processing for long-running scanning operations:
- Book discovery and metadata extraction
- External API querying with rate limiting and intelligent degradation
- Progress tracking and status updates
- Error handling and retry logic
- Resumable scan sessions
"""

import logging
import os
import time
from typing import Dict, List, Optional

from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist

from books.models import Book, FileMove, ScanFolder, ScanSession
from books.scanner import folder as folder_scanner
from books.scanner.intelligent import IntelligentAPIScanner

logger = logging.getLogger("books.scanner")


class ScanProgress:
    """Track scanning progress and provide status updates."""

    def __init__(self, job_id: str):
        self.job_id = job_id
        self.cache_key = f"scan_progress_{job_id}"
        self.start_time = time.time()

    def update(self, current: int, total: int, status: str, details: str = ""):
        """Update scan progress."""
        progress_data = {
            "job_id": self.job_id,
            "current": current,
            "total": total,
            "percentage": int((current / total * 100)) if total > 0 else 0,
            "status": status,
            "details": details,
            "start_time": self.start_time,
            "current_time": time.time(),
            "elapsed_time": time.time() - self.start_time,
        }

        # Calculate ETA
        if current > 0 and total > current:
            time_per_item = progress_data["elapsed_time"] / current
            remaining_items = total - current
            eta_seconds = time_per_item * remaining_items
            progress_data["eta_seconds"] = eta_seconds
        else:
            progress_data["eta_seconds"] = None

        cache.set(self.cache_key, progress_data, timeout=3600)  # 1 hour
        logger.info(f"[SCAN PROGRESS] {status}: {current}/{total} ({progress_data['percentage']}%)")

    def complete(self, success: bool, message: str = "", error: str = ""):
        """Mark scan as complete and remove from active scans."""
        final_data = {
            "job_id": self.job_id,
            "completed": True,
            "success": success,
            "message": message,
            "error": error,
            "start_time": self.start_time,
            "end_time": time.time(),
            "total_time": time.time() - self.start_time,
        }
        cache.set(self.cache_key, final_data, timeout=86400)  # 24 hours

        # Remove from active scans list
        job_ids = cache.get("active_scan_job_ids", [])
        if self.job_id in job_ids:
            job_ids.remove(self.job_id)
            cache.set("active_scan_job_ids", job_ids, timeout=3600)

    def get_status(self) -> Dict:
        """Get current progress status."""
        return cache.get(self.cache_key, {})


class ProgressBridge:
    """Bridge between folder_scanner's ScanStatus and cache-based ScanProgress.

    This allows the folder scanner to update progress that the UI can see.
    """

    def __init__(self, scan_progress: ScanProgress):
        self.scan_progress = scan_progress
        self._progress = 0
        self._message = ""
        self._processed_files = 0
        self._total_files = 0
        self.last_processed_file = None

    @property
    def processed_files(self):
        return self._processed_files

    @processed_files.setter
    def processed_files(self, value):
        """Update processed files count."""
        self._processed_files = value
        # Note: Cache update happens in progress.setter when update_scan_progress() is called

    @property
    def total_files(self):
        return self._total_files

    @total_files.setter
    def total_files(self, value):
        """Update total files count."""
        self._total_files = value

    @property
    def progress(self):
        return self._progress

    @progress.setter
    def progress(self, value):
        """Update progress percentage (0-100)."""
        self._progress = value
        # Use actual file counts if available, otherwise use percentage
        if self._total_files > 0 and self._processed_files > 0:
            # Update with actual file counts
            self.scan_progress.update(self._processed_files, self._total_files, "Scanning folder", self._message or f"Processing file {self._processed_files}/{self._total_files}")
        else:
            # Fallback to percentage-based progress
            mapped_progress = 10 + int(value * 0.85)
            self.scan_progress.update(mapped_progress, 100, "Scanning folder", self._message or f"{self._progress}% complete")

    @property
    def message(self):
        return self._message

    @message.setter
    def message(self, value):
        """Update status message."""
        self._message = value

    def save(self):
        """No-op save method to match ScanStatus interface."""
        pass


class BackgroundScanner:
    """Background scanner for processing books with intelligent API management."""

    def __init__(self, job_id: str):
        self.job_id = job_id
        self.progress = ScanProgress(job_id)
        self.intelligent_scanner: Optional[IntelligentAPIScanner] = None
        self.scan_session: Optional[ScanSession] = None
        self.api_mode = "adaptive"  # 'full', 'partial', 'internal_only', 'adaptive'
        self.ai_recognizer = self._initialize_ai_system()

    def _initialize_ai_system(self):
        """Initialize the AI filename recognition system used during scanning."""
        try:
            from books.scanner.ai import initialize_ai_system

            return initialize_ai_system()
        except Exception as e:
            logger.error(f"[BACKGROUND SCAN] Failed to initialize AI system: {e}")
            return None

    def report_progress(self, current: int, total: int, message: str = ""):
        """Report progress during scanning."""
        self.progress.update(current, total, "Processing", message)

    def scan_folder(
        self,
        folder_path: str,
        language: str = None,
        enable_external_apis: bool = True,
        content_type: str = None,
    ) -> Dict:
        """Scan a folder for books with intelligent API management."""
        try:
            logger.info(f"[BACKGROUND SCAN] Starting intelligent scan of {folder_path}")

            # Initialize intelligent scanner if APIs are enabled
            if enable_external_apis:
                self.intelligent_scanner = IntelligentAPIScanner()
                self.scan_session = self.intelligent_scanner.session

                # Get API availability recommendations
                recommendations = self.intelligent_scanner.get_scanning_recommendations()
                logger.info(f"[BACKGROUND SCAN] API recommendations: {recommendations}")

                # Adjust scanning mode based on API availability
                if not recommendations["available_apis"]:
                    logger.warning("[BACKGROUND SCAN] No APIs available, switching to internal-only mode")
                    self.api_mode = "internal_only"
                    enable_external_apis = False
                elif len(recommendations["available_apis"]) < len(recommendations["api_status"]):
                    logger.info(f"[BACKGROUND SCAN] Partial API availability: {recommendations['available_apis']}")
                    self.api_mode = "partial"
                else:
                    self.api_mode = "full"
            else:
                self.api_mode = "internal_only"

            self.progress.update(
                0,
                100,
                "Initializing",
                f"Scanning folder: {folder_path} (Mode: {self.api_mode})",
            )

            # Get or create scan folder
            scan_folder = ScanFolder.objects.filter(path=folder_path).first()
            if not scan_folder:
                scan_folder = ScanFolder.objects.create(
                    path=folder_path,
                    language=language or "en",
                    content_type=content_type or "ebooks",
                    name=folder_path.split("/")[-1] or folder_path.split("\\")[-1],
                )
            else:
                # Update content_type if provided
                if content_type:
                    scan_folder.content_type = content_type
                    scan_folder.save()

            # Use proper folder scanning with content-type support
            self.progress.update(10, 100, "Scanning folder", "Processing files by content type...")

            # Create progress bridge to forward folder scanner progress updates to cache
            progress_bridge = ProgressBridge(self.progress)

            # Initialize progress bridge fields for folder scanner
            progress_bridge.processed_files = 0
            progress_bridge.total_files = 0

            try:
                # Use the folder scanner directly which supports content-type processing
                folder_scanner.scan_directory(
                    directory=folder_path,
                    scan_folder=scan_folder,
                    rescan=False,  # This is a new scan, not a rescan
                    scan_status=progress_bridge,  # Pass bridge to enable live progress updates
                    enable_external_apis=enable_external_apis,
                    ai_recognizer=self.ai_recognizer,
                )

                # Count processed books for the progress report
                processed_count = Book.objects.filter(scan_folder=scan_folder).count()

                error_count = 0  # folder_scanner handles errors internally

            except Exception as e:
                logger.error(f"[BACKGROUND SCAN] Error during folder scan: {e}")
                processed_count = 0
                error_count = 1

            # Complete the intelligent scan session
            if self.intelligent_scanner:
                self.intelligent_scanner.complete_session()

            # Update scan folder's last_scanned timestamp
            from django.utils import timezone

            scan_folder.last_scanned = timezone.now()
            scan_folder.save(update_fields=["last_scanned"])

            # Create ScanHistory record for the dashboard
            self._create_scan_history(
                scan_folder=scan_folder,
                status="completed",
                books_added=processed_count,
                errors_count=error_count,
            )

            # Finalize
            self.progress.update(95, 100, "Finalizing", "Cleaning up...")

            success_message = f"Processed {processed_count} books"
            if error_count > 0:
                success_message += f" ({error_count} errors)"

            self.progress.complete(
                True,
                success_message,
                f"{error_count} errors occurred" if error_count > 0 else "",
            )

            # Trigger queue processing to start next queued scan
            try:
                from books.views.scanning import _check_and_process_queue

                _check_and_process_queue()
                logger.info("[QUEUE] Triggered queue processing after scan completion")
            except Exception as e:
                logger.warning(f"[QUEUE] Failed to trigger queue processing: {e}")

            result = {
                "success": True,
                "books_processed": processed_count,
                "errors": error_count,
                "message": success_message,
            }

            # Add intelligent API information to result
            if self.intelligent_scanner:
                recommendations = self.intelligent_scanner.get_scanning_recommendations()
                result.update(
                    {
                        "api_mode": self.api_mode,
                        "available_apis": recommendations["available_apis"],
                        "session_id": self.intelligent_scanner.session_id,
                        "books_needing_retry": (len(self.scan_session.resume_queue) if self.scan_session else 0),
                    }
                )

            return result

        except Exception as e:
            logger.error(f"[BACKGROUND SCAN] Fatal error: {e}")
            if self.intelligent_scanner:
                self.intelligent_scanner.complete_session()
            self.progress.complete(False, "", str(e))

            # Create failed ScanHistory record
            self._create_scan_history(
                scan_folder=scan_folder if "scan_folder" in dir() else None,
                status="failed",
                books_added=0,
                errors_count=1,
                error_message=str(e),
            )

            # Trigger queue processing even on failure, so next scan can start
            try:
                from books.views.scanning import _check_and_process_queue

                _check_and_process_queue()
                logger.info("[QUEUE] Triggered queue processing after scan failure")
            except Exception as queue_error:
                logger.warning(f"[QUEUE] Failed to trigger queue processing: {queue_error}")

            return {"success": False, "error": str(e)}

    def _create_scan_history(self, scan_folder, status, books_added=0, errors_count=0, error_message=""):
        """Create a ScanHistory record for the scanning dashboard."""
        try:
            from django.utils import timezone

            from books.models import ScanHistory

            progress_data = self.progress.get_status()
            start_time = progress_data.get("start_time", 0)
            end_time = progress_data.get("end_time", time.time()) if status == "completed" else time.time()
            total_files = progress_data.get("total", 0)
            processed = progress_data.get("current", 0)
            duration = int(end_time - start_time) if start_time > 0 else 0

            from datetime import datetime
            from datetime import timezone as dt_timezone

            started_at = datetime.fromtimestamp(start_time, tz=dt_timezone.utc) if start_time > 0 else timezone.now()
            completed_at = datetime.fromtimestamp(end_time, tz=dt_timezone.utc) if end_time > 0 else timezone.now()

            ScanHistory.objects.create(
                job_id=self.job_id,
                scan_type="scan",
                folder_path=scan_folder.path if scan_folder else "",
                folder_name=scan_folder.name if scan_folder else "Unknown",
                status=status,
                started_at=started_at,
                completed_at=completed_at,
                duration_seconds=duration,
                total_files_found=total_files,
                files_processed=processed,
                books_added=books_added,
                errors_count=errors_count,
                error_message=error_message,
                scan_folder=scan_folder,
            )
            logger.info(
                f"[SCAN HISTORY] Created {status} record for {scan_folder.name if scan_folder else 'Unknown'} "
                f"({processed}/{total_files} files, {books_added} books, {duration}s)"
            )
        except Exception as e:
            logger.warning(f"[SCAN HISTORY] Failed to create history record: {e}")

    def resume_scan(
        self,
        folder_path: str = None,
        language: str = None,
        enable_external_apis: bool = True,
    ) -> Dict:
        """Resume an interrupted scan, completing metadata for existing books first."""
        import json

        from books.models import FinalMetadata, ScanStatus

        try:
            status = ScanStatus.objects.filter(status="Running").order_by("-started").first()
            if not status:
                logger.info("[BACKGROUND RESUME] No interrupted scan found, starting new scan")
                return self.scan_folder(folder_path, language, enable_external_apis)

            logger.info(f"[BACKGROUND RESUME] Resuming from: {status.last_processed_file or 'beginning'}")

            if status.scan_folders:
                try:
                    folders_to_scan = json.loads(status.scan_folders)
                except json.JSONDecodeError:
                    logger.error("[BACKGROUND RESUME] Could not parse saved scan folders, starting new scan")
                    return self.scan_folder(folder_path, language, enable_external_apis)
            elif folder_path:
                folders_to_scan = [folder_path]
            else:
                folders_to_scan = list(ScanFolder.objects.filter(is_active=True).values_list("path", flat=True))

            self.progress.update(0, 100, "Resuming", "Resuming interrupted scan...")

            # Complete metadata for books that exist but were never fully processed
            incomplete_books = (
                Book.objects.filter(scan_folder__path__in=folders_to_scan).exclude(id__in=FinalMetadata.objects.values_list("book_id", flat=True)).exclude(is_corrupted=True)
            )
            total_incomplete = incomplete_books.count()
            for i, book in enumerate(incomplete_books, 1):
                try:
                    from books.scanner.extractors.content_isbn import ensure_content_isbn

                    ensure_content_isbn(book)
                except Exception as e:
                    logger.warning(f"[BACKGROUND RESUME] Content ISBN failed for book {book.id}: {e}")

                try:
                    folder_scanner.query_metadata_and_covers(book)
                    folder_scanner.resolve_final_metadata(book)
                except Exception as e:
                    logger.error(f"[BACKGROUND RESUME] Metadata completion failed for book {book.id}: {e}")

                self.progress.update(int((i / total_incomplete) * 10), 100, "Completing metadata", f"Book {i}/{total_incomplete}")

            processed_count = 0
            error_count = 0
            progress_bridge = ProgressBridge(self.progress)
            progress_bridge.processed_files = 0
            progress_bridge.total_files = 0

            for path in folders_to_scan:
                scan_folder_obj, _ = ScanFolder.objects.get_or_create(path=path, defaults={"is_active": True})
                try:
                    folder_scanner.scan_directory(
                        directory=path,
                        scan_folder=scan_folder_obj,
                        rescan=False,
                        scan_status=progress_bridge,
                        resume_from=status.last_processed_file,
                        enable_external_apis=enable_external_apis,
                        ai_recognizer=self.ai_recognizer,
                    )
                    processed_count += Book.objects.filter(scan_folder=scan_folder_obj).count()
                except Exception as e:
                    logger.error(f"[BACKGROUND RESUME] Error scanning folder {path}: {e}")
                    error_count += 1

            status.status = "Completed"
            status.last_processed_file = None
            status.save()

            success_message = f"Resumed scan processed {processed_count} books"
            if error_count:
                success_message += f" ({error_count} folder errors)"

            self.progress.complete(True, success_message, f"{error_count} errors occurred" if error_count else "")

            try:
                from books.views.scanning import _check_and_process_queue

                _check_and_process_queue()
            except Exception as e:
                logger.warning(f"[QUEUE] Failed to trigger queue processing: {e}")

            return {"success": True, "books_processed": processed_count, "errors": error_count, "message": success_message}

        except Exception as e:
            logger.error(f"[BACKGROUND RESUME] Fatal error: {e}")
            self.progress.complete(False, "", str(e))
            return {"success": False, "error": str(e)}

    def _process_single_book(self, book_path: str, scan_folder: ScanFolder, enable_external_apis: bool) -> bool:
        """Process a single book file with intelligent API management."""
        try:
            # Create book record
            book = folder_scanner.create_book_from_file(book_path, scan_folder)
            if not book:
                return False

            # Extract internal metadata
            folder_scanner.extract_internal_metadata(book)

            # Use intelligent API scanner if enabled
            if enable_external_apis and self.intelligent_scanner and self.api_mode != "internal_only":
                try:
                    # Use intelligent scanner for graceful degradation
                    api_result = self.intelligent_scanner.scan_book_with_intelligence(book, force_all_apis=(self.api_mode == "full"))

                    # Log API usage details
                    if api_result["apis_succeeded"]:
                        logger.info(f"[INTELLIGENT API] Book {book.id}: Success with {api_result['apis_succeeded']}")
                    if api_result["apis_failed"]:
                        logger.warning(f"[INTELLIGENT API] Book {book.id}: Failed with {api_result['apis_failed']}")

                except Exception as api_error:
                    logger.warning(f"[INTELLIGENT API] API error for book {book.id}: {api_error}")
                    # Continue without failing - graceful degradation
                    logger.info(f"[BACKGROUND SCAN] Continuing without APIs for book {book.id}")

            # Sync final metadata if available
            if hasattr(book, "finalmetadata"):
                book.finalmetadata.sync_from_sources()

            return True

        except Exception as e:
            logger.error(f"[BACKGROUND SCAN] Error processing {book_path}: {e}")
            return False

    def rescan_existing_books(self, book_ids: List[int], enable_external_apis: bool = True) -> Dict:
        """Rescan existing books for updated metadata."""
        try:
            total_books = len(book_ids)
            logger.info(f"[BACKGROUND RESCAN] Starting rescan of {total_books} books")

            self.progress.update(0, 100, "Initializing", f"Rescanning {total_books} books")

            processed_count = 0
            error_count = 0
            missing_moved = 0

            for i, book_id in enumerate(book_ids):
                try:
                    current_progress = int((i / total_books) * 90)  # 0-90% for processing

                    book = Book.objects.get(id=book_id)

                    # A moved book (a completed FileMove row in pending_deletion
                    # or purged) whose destination file is gone has nothing to
                    # re-extract; re-running extraction would flag a valid moved
                    # book as corrupted. Report it instead of touching it (rule 6).
                    is_moved = FileMove.objects.filter(
                        book=book,
                        state__in=[FileMove.State.PENDING_DELETION, FileMove.State.PURGED],
                    ).exists()
                    book_path = book.primary_file.file_path if book.primary_file else ""
                    if is_moved and (not book_path or not os.path.exists(book_path)):
                        logger.warning(
                            f"[BACKGROUND RESCAN] moved book file missing: book {book.id}, path {book_path}"
                        )
                        missing_moved += 1
                        continue

                    self.progress.update(
                        current_progress,
                        100,
                        "Rescanning books",
                        f"Rescanning: {book.finalmetadata.final_title if hasattr(book, 'finalmetadata') else 'Unknown'}",
                    )

                    # Re-extract internal metadata
                    folder_scanner.extract_internal_metadata(book)

                    # Ensure content ISBN is scanned first (local step) before any external queries
                    try:
                        from books.scanner.extractors.content_isbn import ensure_content_isbn

                        ensure_content_isbn(book)
                    except Exception as isbn_error:
                        logger.warning(f"[BACKGROUND RESCAN] Content ISBN failed for {book.id}: {isbn_error}")

                    # An approved book's final metadata is human-reviewed and must
                    # never be overwritten by a rescan: skip the external query and
                    # final resolution entirely (rules 1, 2 and 4). Internal and
                    # ISBN extraction above still run.
                    try:
                        is_approved = book.finalmetadata.is_reviewed
                    except ObjectDoesNotExist:
                        is_approved = False

                    # Re-query external APIs
                    if enable_external_apis and not is_approved:
                        folder_scanner.query_external_metadata(book)
                    elif enable_external_apis and is_approved:
                        logger.info(f"[BACKGROUND RESCAN] Skipping external query for approved book {book.id}")

                    processed_count += 1

                    # Add delay
                    time.sleep(0.5)  # Longer delay for rescanning to be gentler on APIs

                except Book.DoesNotExist:
                    logger.warning(f"[BACKGROUND RESCAN] Book {book_id} not found")
                    error_count += 1
                except Exception as e:
                    logger.error(f"[BACKGROUND RESCAN] Error rescanning book {book_id}: {e}")
                    error_count += 1

            # Finalize
            self.progress.update(95, 100, "Finalizing", "Updating final metadata...")

            success_message = f"Rescanned {processed_count} books"
            if error_count > 0:
                success_message += f" ({error_count} errors)"

            self.progress.complete(
                True,
                success_message,
                f"{error_count} errors occurred" if error_count > 0 else "",
            )

            # Trigger queue processing to start next queued scan
            try:
                from books.views.scanning import _check_and_process_queue

                _check_and_process_queue()
                logger.info("[QUEUE] Triggered queue processing after rescan completion")
            except Exception as e:
                logger.warning(f"[QUEUE] Failed to trigger queue processing: {e}")

            return {
                "success": True,
                "books_processed": processed_count,
                "errors": error_count,
                "missing_moved": missing_moved,
                "message": success_message,
            }

        except Exception as e:
            logger.error(f"[BACKGROUND RESCAN] Fatal error: {e}")
            self.progress.complete(False, "", str(e))

            # Trigger queue processing even on failure, so next scan can start
            try:
                from books.views.scanning import _check_and_process_queue

                _check_and_process_queue()
                logger.info("[QUEUE] Triggered queue processing after rescan failure")
            except Exception as queue_error:
                logger.warning(f"[QUEUE] Failed to trigger queue processing: {queue_error}")

            return {"success": False, "error": str(e)}


# Background job functions for Django-RQ
def background_scan_folder(
    job_id: str,
    folder_path: str,
    language: str = None,
    enable_external_apis: bool = True,
    content_type: str = None,
    resume: bool = False,
):
    """Background job for scanning a folder."""
    import inspect

    # Log the function call with all arguments
    frame = inspect.currentframe()
    args, _, _, values = inspect.getargvalues(frame)
    logger.info("[FUNCTION CALL] background_scan_folder called with:")
    for arg in args:
        logger.info(f"  {arg} = {values[arg]}")

    # Also log the original arguments if this was called via *args
    all_args = inspect.getfullargspec(background_scan_folder)
    logger.info(f"[FUNCTION SIGNATURE] Expected: {all_args}")

    scanner = BackgroundScanner(job_id)
    if resume:
        return scanner.resume_scan(folder_path, language, enable_external_apis)
    return scanner.scan_folder(folder_path, language, enable_external_apis, content_type)


def background_rescan_books(job_id: str, book_ids: List[int], enable_external_apis: bool = True):
    """Background job for rescanning existing books."""
    scanner = BackgroundScanner(job_id)
    return scanner.rescan_existing_books(book_ids, enable_external_apis)


def get_scan_progress(job_id: str) -> Dict:
    """Get the progress of a background scan job."""
    progress = ScanProgress(job_id)
    return progress.get_status()


def add_active_scan(job_id: str):
    """Add a job ID to the active scans list."""
    job_ids = cache.get("active_scan_job_ids", [])
    if job_id not in job_ids:
        job_ids.append(job_id)
        cache.set("active_scan_job_ids", job_ids, timeout=3600)


def scan_folder_in_background(
    folder_id: int,
    folder_path: str,
    folder_name: str,
    content_type: str,
    language: str,
    enable_external_apis: bool = True,
):
    """Trigger a background scan for a specific scan folder."""
    import threading
    import uuid

    # Generate unique job ID
    job_id = str(uuid.uuid4())

    # Add to active scans
    add_active_scan(job_id)

    # Log function parameters for debugging
    logger.info(
        f"[DEBUG] scan_folder_in_background received: folder_id={folder_id}, folder_path={folder_path}, "
        f"folder_name={folder_name}, content_type={content_type}, language={language}, "
        f"enable_external_apis={enable_external_apis}"
    )
    logger.info(
        f"[DEBUG] Calling background_scan_folder with args: job_id={job_id}, folder_path={folder_path}, "
        f"language={language}, enable_external_apis={enable_external_apis}, content_type={content_type}"
    )

    # Start background scan thread
    thread = threading.Thread(
        target=background_scan_folder,
        args=(job_id, folder_path, language, enable_external_apis, content_type),
        daemon=True,
        name="background_scan_folder",
    )

    logger.info(f"[THREAD START] Creating background thread for job {job_id}")

    try:
        thread.start()
        logger.info(f"[THREAD STARTED] Background thread started for job {job_id}, thread: {thread.name}")
        logger.info(f"Started background scan for folder '{folder_name}' (ID: {folder_id}, Job ID: {job_id})")
    except Exception as e:
        logger.error(f"[THREAD ERROR] Failed to start thread: {e}")
        raise

    return job_id


def get_all_active_scans() -> List[Dict]:
    """Get all currently active scan jobs.

    A scan is registered via ``add_active_scan`` the moment it starts, but its
    first ``ScanProgress.update`` only fires after the background thread has
    finished initialising (AI system + API availability checks), which can take
    seconds. During that window the progress cache entry does not exist yet, so
    the previous implementation silently dropped the job and the dashboard
    showed "No active scan jobs" even though a scan was running. Surface a
    synthetic "Starting" entry for any registered job whose progress has not
    been written yet.
    """
    job_ids = cache.get("active_scan_job_ids", [])
    active_scans = []

    for job_id in job_ids:
        progress_data = cache.get(f"scan_progress_{job_id}")
        if progress_data:
            # Safety net for jobs whose ``complete()`` wrote a terminal entry but
            # failed to remove themselves from the active list.
            if progress_data.get("completed", False):
                continue
            active_scans.append(progress_data)
        else:
            active_scans.append(
                {
                    "job_id": job_id,
                    "current": 0,
                    "total": 0,
                    "percentage": 0,
                    "status": "Starting",
                    "details": "Initialising scan...",
                    "start_time": None,
                }
            )

    return active_scans


def cancel_scan(job_id: str) -> bool:
    """Cancel a background scan job."""
    # This would need to be implemented with a proper job queue
    # For now, just clear the progress
    cache_key = f"scan_progress_{job_id}"
    cache.delete(cache_key)
    return True
