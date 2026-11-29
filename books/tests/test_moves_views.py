"""Part B view tests for the read-only moves plan and status pages."""

from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from books.models import FileMove
from books.services.moves import plan_moves
from books.tests.moves_fixtures import MovesFixtureMixin


class _MovesViewBase(MovesFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        User = get_user_model()
        self.user = User.objects.create_user("moveuser", "m@example.com", "pw")
        self.client.force_login(self.user)

    def _plan_url(self):
        return reverse("books:moves_plan")

    def _status_url(self):
        return reverse("books:moves_status")

    def _row(self, book, state, **kwargs):
        return FileMove.objects.create(
            book=book,
            kind=FileMove.Kind.MAIN,
            db_field=FileMove.DBField.FILE_PATH,
            source_path="/tmp/mv/book.pdf",
            target_path="/tmp/mv/out/book.pdf",
            state=state,
            **kwargs,
        )

    def _snapshot(self):
        rows = list(
            FileMove.objects.order_by("pk").values_list(
                "id", "state", "source_path", "target_path", "batch_id"
            )
        )
        files = []
        for p in sorted(Path(self.temp_dir).rglob("*")):
            if p.is_file():
                files.append((str(p.relative_to(self.temp_dir)), p.read_bytes()))
        return rows, files


class MovesPlanViewTests(_MovesViewBase):
    def test_plan_page_shows_total_titles_targets_flags_and_skipped(self):
        planned, _ = self._make_book(
            "alpha.pdf", title="Alpha", author="Jane Doe", cover_path=""
        )
        skipped, _ = self._make_book("skip.pdf", title="Skipped Book", author="John Smith")
        FileMove.objects.create(
            book=skipped,
            kind=FileMove.Kind.MAIN,
            db_field=FileMove.DBField.FILE_PATH,
            source_path=skipped.file_path,
            target_path=str(Path(self.temp_dir) / "x" / "skip.pdf"),
            state=FileMove.State.PLANNED,
        )

        resp = self.client.get(self._plan_url())
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()

        self.assertIn("1 books will be moved", content)
        self.assertIn("Alpha", content)
        self.assertIn("Doe, Jane - Alpha.pdf", content)
        self.assertIn("cover-missing", content)
        self.assertIn("unresolved planned (recover_file_moves --apply)", content)
        self.assertIn("Skipped Book", content)  # skipped book title
        self.assertIn("Smith, John", content)  # skipped book author

    def test_plan_page_calls_plan_moves_with_count_total_and_page_limit(self):
        empty = {"planned": [], "skipped": [], "total": 0}
        with mock.patch("books.views.moves.plan_moves", return_value=empty) as pm:
            resp = self.client.get(self._plan_url())
        self.assertEqual(resp.status_code, 200)
        pm.assert_called_once_with(limit=200, count_total=True)

    def test_plan_page_caps_rows_but_counts_total(self):
        self._make_book("b1.pdf", title="aa", author="Jane Doe")
        self._make_book("b2.pdf", title="bb", author="Jane Doe")
        b3, _ = self._make_book("b3.pdf", title="cc", author="Jane Doe")

        def _limit_two(**kwargs):
            kwargs["limit"] = 2
            return plan_moves(**kwargs)

        with mock.patch("books.views.moves.plan_moves", side_effect=_limit_two):
            resp = self.client.get(self._plan_url())
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()

        self.assertIn("3 books will be moved", content)
        self.assertIn("showing the first 2", content)
        self.assertNotIn("Doe, Jane - cc.pdf", content)  # beyond the cap
        self.assertIn("Doe, Jane - aa.pdf", content)
        self.assertIn("Doe, Jane - bb.pdf", content)


class MovesStatusViewTests(_MovesViewBase):
    def test_status_page_shows_counts_review_failed_and_in_flight(self):
        book, _ = self._make_book("m.pdf", title="Moved")
        self._row(book, FileMove.State.NEEDS_REVIEW, review_flags=["cover-missing"])
        self._row(book, FileMove.State.FAILED, error="boom")
        self._row(book, FileMove.State.PLANNED)

        resp = self.client.get(self._status_url())
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()

        self.assertIn("planned", content)
        self.assertIn("needs_review", content)
        self.assertIn("failed", content)
        self.assertIn("cover-missing", content)  # needs_review flag code
        self.assertIn("boom", content)  # failed error
        self.assertIn(
            "1 moves are in flight. Recover them with: python manage.py recover_file_moves --apply",
            content,
        )
        self.assertIn('<meta http-equiv="refresh" content="10">', content)

    def test_status_page_no_in_flight_block_and_no_refresh(self):
        book, _ = self._make_book("m.pdf", title="Moved")
        self._row(book, FileMove.State.PURGED)

        resp = self.client.get(self._status_url())
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()

        self.assertNotIn("moves are in flight", content)
        self.assertNotIn('<meta http-equiv="refresh"', content)

    def test_status_page_shows_title_and_author(self):
        nr, _ = self._make_book("nr.pdf", title="Need Review", author="Jane Doe")
        fl, _ = self._make_book("fl.pdf", title="Failed Book", author="John Smith")
        cp, _ = self._make_book("cp.pdf", title="Completed Book", author="Jane Doe")
        self._row(nr, FileMove.State.NEEDS_REVIEW, review_flags=["cover-missing"])
        self._row(fl, FileMove.State.FAILED, error="boom")
        self._row(cp, FileMove.State.PURGED)

        resp = self.client.get(self._status_url())
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()

        self.assertIn("Need Review", content)
        self.assertIn("Doe, Jane", content)
        self.assertIn("Failed Book", content)
        self.assertIn("Smith, John", content)
        self.assertIn("Completed Book", content)


class MovesViewMethodAndAuthTests(_MovesViewBase):
    def test_both_pages_405_on_post(self):
        for url in (self._plan_url(), self._status_url()):
            resp = self.client.post(url, {})
            self.assertEqual(resp.status_code, 405, url)

    def test_both_pages_redirect_anonymous(self):
        anon = Client()
        for url in (self._plan_url(), self._status_url()):
            resp = anon.get(url)
            self.assertEqual(resp.status_code, 302, url)
            self.assertIn("/login/", resp.url, url)


class MovesReadOnlyTests(_MovesViewBase):
    def test_neither_page_changes_files_or_journal(self):
        book, _ = self._make_book("m.pdf", title="Moved")
        self._row(book, FileMove.State.PLANNED)
        before = self._snapshot()

        self.assertEqual(self.client.get(self._plan_url()).status_code, 200)
        self.assertEqual(self.client.get(self._status_url()).status_code, 200)

        self.assertEqual(self._snapshot(), before)
