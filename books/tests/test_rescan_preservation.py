"""Rescan preservation (J5 PR 3 part 1): rules 3-6 of TASK.md 7a.

A rescan of a scan folder, by book ID or by folder, may add or refresh source
rows and re-extract file facts. It must never (rules from TASK.md 7a):

  3. change ``BookFile`` paths, the ``FileMove`` journal or the archive of a
     moved book, or queue a moved book again;
  4. change or delete a reviewed ``Author`` row written by ``set_author_order``;
  5. lift a hold (``rejected_ids.txt``) or a review flag;
  6. delete the rows of a book whose file is missing (a missing file of a moved
     book is reported, not deleted); a normal un-moved book whose file is missing
     is still marked deleted exactly as today.

Rules 1 and 2 already have tests (``test_resync_final_metadata.py`` /
``test_resync_final_metadata_service.py`` and ``test_review_lifecycle.py``), so
this file adds only rules 3-6.

The shared scenario below builds a temp scan folder with approved books, a
``DESTINATION_ROOT`` beside it, and moves books through the REAL pipeline
(``start_move_job(run_in_thread=False)`` + ``run_move_job``) so ``FileMove``
rows, the archive and the ``BookFile`` target paths exist exactly as in
production, then rescans through the same folder-scanner entry point the UI and
commands use for a folder rescan (``scan_directory(..., rescan=True,
enable_external_apis=False)``).
"""

import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django.test import TestCase

from books.models import Author, Book, BookFile, FileMove, FinalMetadata
from books.scanner.folder import scan_directory
from books.services.authors import store_author_order
from books.services.batches import add_holds
from books.services.moves import plan_moves
from books.services.move_jobs import run_move_job, start_move_job
from books.tests.test_helpers import create_test_book_with_file, create_test_scan_folder


class _RescanScenario(TestCase):
    """A temp scan folder, a sibling destination root, a real move, a rescan.

    Every on-disk root lives inside ``self.temp_dir``: the scan folder, the
    destination root (``DESTINATION_ROOT``), the default archive root (a sibling
    ``Archive [To Delete]``) and ``MOVE_JOBS_DIR``. ``DESTINATION_ROOT`` and
    ``MOVE_JOBS_DIR`` are enabled for the whole test so the move and the rescan
    observe the same configuration. No external API is enabled and no test
    starts a thread (the move-job keep-alive helper is patched to a no-op).
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.temp_dir, ignore_errors=True))
        self.scan_dir = Path(self.temp_dir) / "scan"
        self.scan_dir.mkdir(parents=True, exist_ok=True)
        self.dest_root = Path(self.temp_dir) / "dest"
        self.scan_folder = create_test_scan_folder(temp_dir=str(self.scan_dir), name="Scan Folder")
        self.jobs_dir = Path(self.temp_dir) / "move_jobs"

        # run_move_job is called synchronously; never start the keep-alive thread.
        self._keepalive = mock.patch(
            "books.services.move_jobs._start_keepalive",
            return_value=lambda: None,
            create=True,
        )
        self._keepalive.start()
        self.addCleanup(self._keepalive.stop)

        self._settings = self.settings(
            DESTINATION_ROOT=str(self.dest_root),
            MOVE_JOBS_DIR=str(self.jobs_dir),
        )
        self._settings.enable()
        self.addCleanup(self._settings.disable)

    def _make_book(
        self,
        name,
        *,
        title=None,
        author="",
        language="en",
        series="",
        is_reviewed=True,
        unresolved_reason="",
    ):
        """Create a book with a real temp file and a ``FinalMetadata`` row.

        Returns ``(book, path)``. The file lives in the scan folder; the cover is
        a shared valid JPEG outside the scan folder (so the move treats it as a
        synthesized keep-source companion, matching the moves fixtures).
        """
        path = self.scan_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4 fake pdf " + name.encode())
        book = create_test_book_with_file(
            file_path=str(path),
            file_format="pdf",
            scan_folder=self.scan_folder,
            content_type="ebook",
        )
        cover = Path(self.temp_dir) / "_default_cover.jpg"
        if not cover.exists():
            cover.write_bytes(b"\xff\xd8\xff\xd9")
        FinalMetadata.objects.create(
            book=book,
            final_title=title if title is not None else Path(name).stem,
            is_reviewed=is_reviewed,
            language=language,
            final_author=author,
            final_series=series,
            final_cover_path=str(cover),
            unresolved_reason=unresolved_reason,
        )
        return book, path

    def _move(self, expected):
        """Run the real pipeline synchronously and assert it moved the books."""
        started = start_move_job(expected, run_in_thread=False)
        self.assertNotIn("refusal", started, started)
        run_move_job(started["job_id"])

    def _rescan(self):
        """Rescan the scan folder through the folder-scanner entry point."""
        scan_directory(str(self.scan_dir), self.scan_folder, rescan=True, enable_external_apis=False)

    def _normal_scan(self):
        """The normal folder scan (rescan=False) that background_scan_folder runs."""
        scan_directory(str(self.scan_dir), self.scan_folder, rescan=False, enable_external_apis=False)

    def _rescan_existing_books(self, book_ids):
        """The book-id rescan path (rescan_existing_books), synchronously.

        External APIs stay disabled and the AI filename recognizer is stubbed to
        None so no model is trained or written and no network/thread is started.
        """
        import uuid

        from books.scanner.background import BackgroundScanner

        with mock.patch.object(BackgroundScanner, "_initialize_ai_system", return_value=None):
            scanner = BackgroundScanner(str(uuid.uuid4()))
            return scanner.rescan_existing_books(list(book_ids), enable_external_apis=False)

    def _moved_snapshot(self, books):
        """Capture every fact rule 3 guards: BookFile paths, the FileMove journal
        (ids, states, paths, hashes), the archive bytes and the Book row count.
        """
        book_ids = sorted(b.id for b in books)
        bookfiles = {}
        for bid in book_ids:
            pf = BookFile.objects.filter(book_id=bid).first()
            bookfiles[bid] = (pf.file_path, pf.cover_path, pf.opf_path)
        moves = []
        archives = {}
        for row in FileMove.objects.filter(book_id__in=book_ids).order_by("pk"):
            moves.append(
                (
                    row.pk,
                    row.kind,
                    row.db_field,
                    row.state,
                    row.source_path,
                    row.target_path,
                    row.archived_path,
                    row.tmp_path,
                    row.original_sha256,
                    row.archived_sha256,
                    row.new_sha256,
                    row.batch_id,
                )
            )
            if row.archived_path:
                ap = Path(row.archived_path)
                archives[row.archived_path] = (
                    ap.exists(),
                    ap.read_bytes() if ap.exists() else None,
                )
        return {
            "book_count": Book.objects.count(),
            "bookfiles": bookfiles,
            "moves": moves,
            "archives": archives,
        }

    def _fm_snapshot(self, book):
        """Every concrete FinalMetadata field (rule 1), including is_reviewed."""
        fm = FinalMetadata.objects.get(book=book)
        return {
            f.name: getattr(fm, f.name)
            for f in FinalMetadata._meta.get_fields()
            if getattr(f, "concrete", False)
        }

    @staticmethod
    def _author_fields(author):
        return (
            author.name,
            author.name_normalized,
            author.first_name,
            author.last_name,
            author.is_reviewed,
        )


class Rule3MovedBooksUntouched(_RescanScenario):
    """Rule 3: a folder rescan leaves a moved book exactly as it was."""

    def _snapshot(self, books):
        book_ids = sorted(b.id for b in books)
        bookfiles = {}
        for bid in book_ids:
            pf = BookFile.objects.filter(book_id=bid).first()
            bookfiles[bid] = (pf.file_path, pf.cover_path, pf.opf_path)
        moves = []
        archives = {}
        for row in FileMove.objects.filter(book_id__in=book_ids).order_by("pk"):
            moves.append(
                (
                    row.pk,
                    row.kind,
                    row.db_field,
                    row.state,
                    row.source_path,
                    row.target_path,
                    row.archived_path,
                    row.tmp_path,
                    row.original_sha256,
                    row.archived_sha256,
                    row.new_sha256,
                    row.batch_id,
                )
            )
            if row.archived_path:
                ap = Path(row.archived_path)
                archives[row.archived_path] = (
                    ap.exists(),
                    ap.read_bytes() if ap.exists() else None,
                )
        return {
            "book_count": Book.objects.count(),
            "bookfiles": bookfiles,
            "moves": moves,
            "archives": archives,
        }

    def test_rescan_does_not_change_moved_books(self):
        b1, _ = self._make_book("m1.pdf", title="Moved One", author="Alice Smith")
        b2, _ = self._make_book("m2.pdf", title="Moved Two", author="Bob Jones")
        self._move(2)

        before = self._snapshot([b1, b2])
        self._rescan()
        after = self._snapshot([b1, b2])

        self.assertEqual(after, before)

    def test_plan_moves_does_not_queue_a_moved_book_again(self):
        b1, _ = self._make_book("m1.pdf", title="Moved One", author="Alice Smith")
        b2, _ = self._make_book("m2.pdf", title="Moved Two", author="Bob Jones")
        self._move(2)

        self._rescan()

        planned_ids = {e["id"] for e in plan_moves(count_total=True)["planned"]}
        self.assertNotIn(b1.id, planned_ids)
        self.assertNotIn(b2.id, planned_ids)


class Rule4ReviewedAuthor(_RescanScenario):
    """Rule 4: a rescan does not change or delete a reviewed Author row."""

    @staticmethod
    def _author_fields(author):
        return (
            author.name,
            author.name_normalized,
            author.first_name,
            author.last_name,
            author.is_reviewed,
        )

    def test_rescan_preserves_reviewed_author_row(self):
        # Create the reviewed Author row exactly the way set_author_order writes
        # it (the service behind the management command and the author UI).
        result = store_author_order("Jane Doe", last="Doe", first="Jane", execute=True)
        self.assertFalse(result["refused"], result)
        author = Author.objects.get(pk=result["author_id"])

        before = self._author_fields(author)

        # A NEW book by that author (a "Last, First - Title" filename parses to
        # author "Jane Doe"), then a rescan.
        self._make_book("Doe, Jane - A New Title.pdf", title="A New Title", is_reviewed=False)
        self._rescan()

        self.assertTrue(Author.objects.filter(pk=author.pk).exists())  # not deleted
        author.refresh_from_db()
        self.assertEqual(self._author_fields(author), before)


class Rule5HoldsAndReviewFlags(_RescanScenario):
    """Rule 5: a rescan does not lift a hold or a review flag."""

    def test_rescan_keeps_hold_and_review_flags(self):
        # An un-reviewed book that stays in the scan folder, held in
        # rejected_ids.txt and carrying a review flag (unresolved_reason).
        book, _ = self._make_book(
            "held.pdf",
            title="Held Book",
            is_reviewed=False,
            unresolved_reason="language_disagreement",
        )
        manifest_dir = Path(self.temp_dir) / "manifests"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        add_holds([book.id], str(manifest_dir), "cover rejected")

        holds_path = manifest_dir / "rejected_ids.txt"
        holds_before = holds_path.read_text()
        fm = FinalMetadata.objects.get(book=book)
        is_reviewed_before = fm.is_reviewed
        unresolved_before = fm.unresolved_reason

        self._rescan()

        self.assertEqual(holds_path.read_text(), holds_before)
        fm.refresh_from_db()
        self.assertEqual(fm.is_reviewed, is_reviewed_before)
        self.assertEqual(fm.unresolved_reason, unresolved_before)


class Rule6MissingFile(_RescanScenario):
    """Rule 6: a moved book's missing file is reported, its rows kept; a normal
    un-moved book whose file is missing is still marked deleted."""

    def test_missing_moved_book_file_keeps_rows_undeleted(self):
        book, _ = self._make_book("m.pdf", title="Moved", author="Carol Smith")
        self._move(1)

        # Delete the moved book's file where it now lives (the destination root).
        target = Path(BookFile.objects.filter(book=book).first().file_path)
        self.assertTrue(target.exists(), target)
        target.unlink()

        self._rescan()

        self.assertTrue(Book.objects.filter(pk=book.pk).exists())
        book_obj = Book.objects.get(pk=book.pk)
        self.assertIsNone(book_obj.deleted_at)
        self.assertTrue(book_obj.is_available)
        self.assertTrue(BookFile.objects.filter(book=book).exists())
        self.assertTrue(FinalMetadata.objects.filter(book=book).exists())
        self.assertTrue(FileMove.objects.filter(book=book).exists())

    def test_missing_normal_book_file_still_marked_deleted(self):
        book, src = self._make_book("n.pdf", title="Normal", author="David Jones", is_reviewed=False)
        src.unlink()  # the file disappears from the scan folder before the rescan

        self._rescan()

        book_obj = Book.objects.get(pk=book.pk)
        self.assertIsNotNone(book_obj.deleted_at)
        self.assertFalse(book_obj.is_available)


class PathARescanExistingBooksMovedById(_RescanScenario):
    """Path A: ``rescan_existing_books`` by id over moved books (rules 3, 1, 6)."""

    def test_rule3_moved_books_untouched(self):
        b1, _ = self._make_book("m1.pdf", title="Moved One", author="Alice Smith")
        b2, _ = self._make_book("m2.pdf", title="Moved Two", author="Bob Jones")
        self._move(2)

        before = self._moved_snapshot([b1, b2])
        self._rescan_existing_books([b1.id, b2.id])
        after = self._moved_snapshot([b1, b2])

        self.assertEqual(after, before)
        planned_ids = {e["id"] for e in plan_moves(count_total=True)["planned"]}
        self.assertNotIn(b1.id, planned_ids)
        self.assertNotIn(b2.id, planned_ids)

    def test_rule1_approved_final_metadata_unchanged(self):
        book, _ = self._make_book("m1.pdf", title="Moved One", author="Alice Smith")
        self._move(1)

        before = self._fm_snapshot(book)
        self._rescan_existing_books([book.id])

        self.assertEqual(self._fm_snapshot(book), before)

    def test_rule6_moved_missing_file_keeps_rows_undeleted(self):
        book, _ = self._make_book("m.pdf", title="Moved", author="Carol Smith")
        self._move(1)
        target = Path(BookFile.objects.filter(book=book).first().file_path)
        self.assertTrue(target.exists(), target)
        target.unlink()

        self._rescan_existing_books([book.id])

        self.assertTrue(Book.objects.filter(pk=book.pk).exists())
        book_obj = Book.objects.get(pk=book.pk)
        self.assertIsNone(book_obj.deleted_at)
        self.assertTrue(book_obj.is_available)
        self.assertTrue(BookFile.objects.filter(book=book).exists())
        self.assertTrue(FinalMetadata.objects.filter(book=book).exists())
        self.assertTrue(FileMove.objects.filter(book=book).exists())


class PathBRescanExistingBooksAuthorHoldMissing(_RescanScenario):
    """Path B: ``rescan_existing_books`` for the reviewed-author book (rule 4),
    the held book (rule 5) and a normal missing-file book (rule 6, today)."""

    def test_rule4_reviewed_author_unchanged(self):
        result = store_author_order("Jane Doe", last="Doe", first="Jane", execute=True)
        self.assertFalse(result["refused"], result)
        author = Author.objects.get(pk=result["author_id"])

        before = self._author_fields(author)

        book, _ = self._make_book("Doe, Jane - A New Title.pdf", title="A New Title", is_reviewed=False)
        self._rescan_existing_books([book.id])

        self.assertTrue(Author.objects.filter(pk=author.pk).exists())
        author.refresh_from_db()
        self.assertEqual(self._author_fields(author), before)

    def test_rule5_hold_and_review_flags_unchanged(self):
        book, _ = self._make_book(
            "held.pdf",
            title="Held Book",
            is_reviewed=False,
            unresolved_reason="language_disagreement",
        )
        manifest_dir = Path(self.temp_dir) / "manifests"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        add_holds([book.id], str(manifest_dir), "cover rejected")

        holds_path = manifest_dir / "rejected_ids.txt"
        holds_before = holds_path.read_text()
        fm = FinalMetadata.objects.get(book=book)
        is_reviewed_before = fm.is_reviewed
        unresolved_before = fm.unresolved_reason

        self._rescan_existing_books([book.id])

        self.assertEqual(holds_path.read_text(), holds_before)
        fm.refresh_from_db()
        self.assertEqual(fm.is_reviewed, is_reviewed_before)
        self.assertEqual(fm.unresolved_reason, unresolved_before)

    def test_rule6_normal_missing_file_today_behaviour(self):
        # rescan_existing_books never runs the missing-file cleanup, so a normal
        # un-moved book whose file is missing is NOT soft-deleted today.
        book, src = self._make_book("n.pdf", title="Normal", author="David Jones", is_reviewed=False)
        src.unlink()

        self._rescan_existing_books([book.id])

        book_obj = Book.objects.get(pk=book.pk)
        self.assertIsNone(book_obj.deleted_at)
        self.assertTrue(book_obj.is_available)


class PathCNormalScanAfterMoves(_RescanScenario):
    """Path C: the normal scan (scan_directory rescan=False, the entry point
    background_scan_folder uses) run after the moves (rule 3)."""

    def test_rule3_moved_books_untouched_by_normal_scan(self):
        b1, _ = self._make_book("m1.pdf", title="Moved One", author="Alice Smith")
        b2, _ = self._make_book("m2.pdf", title="Moved Two", author="Bob Jones")
        self._move(2)

        before = self._moved_snapshot([b1, b2])
        self._normal_scan()
        after = self._moved_snapshot([b1, b2])

        self.assertEqual(after, before)
        planned_ids = {e["id"] for e in plan_moves(count_total=True)["planned"]}
        self.assertNotIn(b1.id, planned_ids)
        self.assertNotIn(b2.id, planned_ids)


class PartDApprovedBookExternalApisOn(_RescanScenario):
    """Part D, external APIs ON: an approved book skips the external query, so
    its final metadata, reviewed Author row and book authors/titles are
    unchanged (rules 1, 2 and 4); a not-approved book is still resolved."""

    def _fake_external(self, book):
        """Simulate external APIs returning DIFFERENT, higher-confidence metadata."""
        from books.models import BookTitle, DataSource
        from books.scanner.resolver import resolve_final_metadata
        from books.utils.author import attach_authors

        external = DataSource.objects.get_or_create(name=DataSource.OPEN_LIBRARY)[0]
        BookTitle.objects.update_or_create(
            book=book,
            title="External Different Title",
            source=external,
            defaults={"confidence": 1.0, "is_active": True},
        )
        attach_authors(book, ["External Different Author"], external, confidence=1.0)
        resolve_final_metadata(book)

    def _rescan_external(self, book_ids):
        import uuid

        from books.scanner.background import BackgroundScanner

        with mock.patch.object(
            BackgroundScanner, "_initialize_ai_system", return_value=None
        ), mock.patch(
            "books.scanner.folder.query_external_metadata", side_effect=self._fake_external
        ):
            scanner = BackgroundScanner(str(uuid.uuid4()))
            return scanner.rescan_existing_books(list(book_ids), enable_external_apis=True)

    def _attach_reviewed_author(self, book, name):
        from books.models import DataSource
        from books.utils.author import attach_authors

        source = DataSource.objects.get_or_create(name=DataSource.INITIAL_SCAN)[0]
        attach_authors(book, [name], source, confidence=0.9)

    def _assert_approved_untouched(self, book, reviewed):
        fm_before = self._fm_snapshot(book)
        author_before = self._author_fields(reviewed)
        authors_before = sorted(book.author_relationships.values_list("author__name", flat=True))
        titles_before = sorted(book.titles.values_list("title", flat=True))

        self._rescan_external([book.id])

        self.assertEqual(self._fm_snapshot(book), fm_before)
        reviewed.refresh_from_db()
        self.assertEqual(self._author_fields(reviewed), author_before)
        self.assertEqual(
            sorted(book.author_relationships.values_list("author__name", flat=True)),
            authors_before,
        )
        self.assertEqual(sorted(book.titles.values_list("title", flat=True)), titles_before)

    def test_approved_unmoved_book_skips_external(self):
        result = store_author_order("Alice Smith", last="Smith", first="Alice", execute=True)
        self.assertFalse(result["refused"], result)
        reviewed = Author.objects.get(pk=result["author_id"])

        book, _ = self._make_book("a1.pdf", title="Approved One", author="Alice Smith")
        self._attach_reviewed_author(book, "Alice Smith")

        self._assert_approved_untouched(book, reviewed)

    def test_approved_moved_book_skips_external(self):
        result = store_author_order("Alice Smith", last="Smith", first="Alice", execute=True)
        self.assertFalse(result["refused"], result)
        reviewed = Author.objects.get(pk=result["author_id"])

        book, _ = self._make_book("a2.pdf", title="Approved Two", author="Alice Smith")
        self._attach_reviewed_author(book, "Alice Smith")
        self._move(1)

        self._assert_approved_untouched(book, reviewed)

    def test_not_approved_book_still_resolved(self):
        book, _ = self._make_book("n1.pdf", title="Unapproved", is_reviewed=False)

        self._rescan_external([book.id])

        fm = FinalMetadata.objects.get(book=book)
        self.assertEqual(fm.final_title, "External Different Title")


class PartDMovedBookMissingFile(_RescanScenario):
    """Part D: a moved book whose destination file is gone is reported, not
    flagged corrupted, and counted in ``missing_moved``; a normal un-moved
    book whose file is missing keeps today's corrupted flag."""

    def test_moved_missing_file_logged_counted_not_corrupted(self):
        book, _ = self._make_book("m.pdf", title="Moved", author="Carol Smith")
        self._move(1)
        target = Path(BookFile.objects.filter(book=book).first().file_path)
        self.assertTrue(target.exists(), target)
        target.unlink()

        with self.assertLogs("books.scanner", level="WARNING") as captured:
            result = self._rescan_existing_books([book.id])

        book_obj = Book.objects.get(pk=book.pk)
        self.assertFalse(book_obj.is_corrupted, "moved missing book must not be flagged corrupted")

        moved_warnings = [
            line
            for line in captured.output
            if "moved book file missing" in line and str(book.id) in line and str(target) in line
        ]
        self.assertEqual(len(moved_warnings), 1, captured.output)
        self.assertEqual(result["missing_moved"], 1)

    def test_not_moved_missing_file_still_corrupted(self):
        path = self.scan_dir / "n.epub"
        path.write_bytes(b"not a real epub")
        book = create_test_book_with_file(
            file_path=str(path),
            file_format="epub",
            scan_folder=self.scan_folder,
            content_type="ebook",
        )
        FinalMetadata.objects.create(book=book, final_title="Normal", is_reviewed=False, language="en")
        path.unlink()

        result = self._rescan_existing_books([book.id])

        book_obj = Book.objects.get(pk=book.pk)
        self.assertTrue(book_obj.is_corrupted, "un-moved missing book keeps today's corrupted flag")
        self.assertEqual(result.get("missing_moved", 0), 0)


class PartDFolderRescanThreadBinding(TestCase):
    """The folder-rescan thread in ``start_book_rescan`` must start
    ``background_scan_folder`` with arguments that bind to its signature, so
    ``folder.name`` never lands in the ``resume`` parameter."""

    def setUp(self):
        self.scan_folder = create_test_scan_folder(name="Rescan Folder")

    def test_folder_rescan_thread_binds_to_signature(self):
        import inspect

        from django.test import RequestFactory

        from books.scanner.background import background_scan_folder
        from books.views.scanning import start_book_rescan

        request = RequestFactory().post(
            "/rescan/", {"rescan_all": "on", "folder_id": str(self.scan_folder.id)}
        )
        request.user = mock.Mock()
        request._messages = mock.Mock()

        with mock.patch("books.views.scanning.threading.Thread") as thread_cls:
            start_book_rescan(request)

        self.assertTrue(thread_cls.called)
        thread_kwargs = thread_cls.call_args.kwargs
        self.assertIs(thread_kwargs.get("target"), background_scan_folder)
        args = thread_kwargs.get("args", ())
        kwargs = thread_kwargs.get("kwargs", {})

        # Binding against the real signature must succeed (the old call passed
        # 8 positional arguments for a 6-parameter signature, raising TypeError).
        bound = inspect.signature(background_scan_folder).bind(*args, **kwargs)
        bound.apply_defaults()
        self.assertEqual(bound.arguments["resume"], True)
        self.assertNotEqual(bound.arguments["resume"], self.scan_folder.name)
