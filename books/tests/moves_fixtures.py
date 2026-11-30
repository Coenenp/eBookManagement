"""Shared fixtures for the moves-page service and view tests.

A single mixin that creates a temporary scan folder and approved books (a real
temp file plus a ``FinalMetadata`` row), the setup that ``test_move_service.py``
and ``test_revert_moves.py`` currently copy inline.  New tests mix it in; the
old tests are left untouched.
"""

import shutil
import tempfile
from pathlib import Path
from unittest import mock

from books.models import FinalMetadata
from books.tests.test_helpers import create_test_book_with_file, create_test_scan_folder


class MovesFixtureMixin:
    """Provides ``self.temp_dir``, ``self.scan_folder`` and ``_make_book``."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.temp_dir, ignore_errors=True))
        self.scan_folder = create_test_scan_folder(temp_dir=self.temp_dir)
        # No test starts the keep-alive thread: ``run_move_job`` is called
        # synchronously, so ``_start_keepalive`` is patched to a no-op.
        self._keepalive = mock.patch(
            "books.services.move_jobs._start_keepalive",
            return_value=lambda: None,
            create=True,
        )
        self._keepalive.start()
        self.addCleanup(self._keepalive.stop)

    def _make_book(
        self,
        name,
        *,
        language="en",
        content_type="ebook",
        title=None,
        author="",
        series="",
        series_number="",
        is_reviewed=True,
        cover_path=None,
        file_format="pdf",
    ):
        """Create an approved book with a real temp file and FinalMetadata.

        Returns ``(book, path)`` where ``path`` is the real source file.
        """
        path = Path(self.temp_dir) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4 fake pdf " + name.encode())
        book = create_test_book_with_file(
            file_path=str(path),
            file_format=file_format,
            scan_folder=self.scan_folder,
            content_type=content_type,
        )
        if cover_path is None:
            cover = Path(self.temp_dir) / "_default_cover.jpg"
            if not cover.exists():
                cover.write_bytes(b"\xff\xd8\xff\xd9")
            cover_path = str(cover)
        FinalMetadata.objects.create(
            book=book,
            final_title=title if title is not None else Path(name).stem,
            is_reviewed=is_reviewed,
            language=language,
            final_author=author,
            final_series=series,
            final_series_number=series_number,
            final_cover_path=cover_path,
        )
        return book, path
